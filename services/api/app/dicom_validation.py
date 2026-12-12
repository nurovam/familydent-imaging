"""Bounded Part-10 import. Originals are never rewritten or extracted by archive paths."""

import hashlib
import re
import stat
import tempfile
import warnings
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import BinaryIO

import pydicom
from pydicom.dataelem import RawDataElement
from pydicom.pixels import get_decoder
from pydicom.uid import (
    ComputedRadiographyImageStorage,
    CTImageStorage,
    DigitalIntraOralXRayImageStorageForPresentation,
    DigitalXRayImageStorageForPresentation,
    EnhancedCTImageStorage,
    ExplicitVRLittleEndian,
    ImplicitVRLittleEndian,
    RLELossless,
)

MIB = 1024**2
UPLOAD_LIMIT = 1024 * MIB
CHUNK_SIZE = 4 * MIB
EXPANDED_LIMIT = 1024 * MIB
INSTANCE_LIMIT = 512 * MIB
DECODED_INSTANCE_LIMIT = 512 * MIB
FILE_LIMIT = 2048
FRAME_LIMIT = 2048
PROFILES = {
    CTImageStorage: "CT",
    EnhancedCTImageStorage: "CT",
    ComputedRadiographyImageStorage: "CR",
    DigitalXRayImageStorageForPresentation: "DX",
    DigitalIntraOralXRayImageStorageForPresentation: "IO",
}
UID = re.compile(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*))+\Z")


class InvalidDicom(Exception):
    """Only a stable code is exposed; never include parser exceptions or filenames."""


@dataclass
class Validated:
    size: int
    frames: int
    decoded_size: int
    modality: str
    study_uid: str
    series_uid: str
    sop_uid: str
    sha256: str
    patient_id: str
    patient_name: str
    birth_date: str


def valid_uid(value: str) -> bool:
    return len(value) <= 64 and UID.fullmatch(value) is not None


def stream_digest(source: BinaryIO) -> str:
    source.seek(0)
    digest = hashlib.sha256()
    while chunk := source.read(MIB):
        digest.update(chunk)
    source.seek(0)
    return digest.hexdigest()


def validate(data: bytes, patient_id: str | None) -> Validated:
    return validate_stream(BytesIO(data), patient_id)


def validate_stream(source: BinaryIO, patient_id: str | None) -> Validated:
    size = source.seek(0, 2)
    if size > INSTANCE_LIMIT or size < 132:
        raise InvalidDicom("INVALID_DICOM")
    source.seek(0)
    try:
        # Keep large pixel elements deferred. Never log parser errors or filenames.
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            ds = pydicom.dcmread(source, force=False, defer_size=MIB)
            uids = [str(ds.StudyInstanceUID), str(ds.SeriesInstanceUID), str(ds.SOPInstanceUID)]
            if not all(valid_uid(uid) for uid in uids):
                raise InvalidDicom("INVALID_UID")
            external = ds.get("PatientID")
            if (
                not isinstance(external, str)
                or not external.strip()
                or len(external) > 64
                or not external.isprintable()
                or (patient_id is not None and external != patient_id)
            ):
                raise InvalidDicom("PATIENT_MISMATCH")
            if str(ds.file_meta.MediaStorageSOPInstanceUID) != uids[2]:
                raise InvalidDicom("INVALID_UID")
            syntax = ds.file_meta.TransferSyntaxUID
            frames = int(ds.get("NumberOfFrames", 1))
            if (
                syntax not in {ExplicitVRLittleEndian, ImplicitVRLittleEndian, RLELossless}
                or ds.SOPClassUID not in PROFILES
                or ds.Modality != PROFILES[ds.SOPClassUID]
                or ds.file_meta.MediaStorageSOPClassUID != ds.SOPClassUID
                or not 1 <= frames <= FRAME_LIMIT
                or int(ds.SamplesPerPixel) != 1
                or int(ds.BitsAllocated) not in {8, 16}
                or not 1 <= ds.BitsStored <= ds.BitsAllocated
                or ds.HighBit != ds.BitsStored - 1
                or ds.PixelRepresentation not in (0, 1)
                or ds.PhotometricInterpretation not in {"MONOCHROME1", "MONOCHROME2"}
            ):
                raise InvalidDicom("UNSUPPORTED_DICOM")
            if ds.SOPClassUID == EnhancedCTImageStorage:
                if (
                    "NumberOfFrames" not in ds
                    or len(ds.SharedFunctionalGroupsSequence) != 1
                    or len(ds.PerFrameFunctionalGroupsSequence) != frames
                ):
                    raise InvalidDicom("INVALID_FRAMES")
            elif frames != 1:
                raise InvalidDicom("INVALID_FRAMES")
            rows, cols = int(ds.Rows), int(ds.Columns)
            frame_size = rows * cols * int(ds.BitsAllocated) // 8
            expected = frame_size * frames
            if (
                not (0 < rows <= 4096 and 0 < cols <= 4096)
                or frame_size > 24 * MIB
                or expected > DECODED_INSTANCE_LIMIT
            ):
                raise InvalidDicom("PIXEL_LIMIT")
            # Reading ds.PixelData would materialize the complete volume. Check
            # both the declared length and the actual bytes available after the tag.
            pixel = ds.get_item(0x7FE00010, keep_deferred=True)
            if not isinstance(pixel, RawDataElement) or pixel.value_tell > size:
                raise InvalidDicom("INVALID_PIXELS")
            if syntax == RLELossless:
                if pixel.length != 0xFFFFFFFF:
                    raise InvalidDicom("INVALID_PIXELS")
                source.seek(pixel.value_tell)
                decoded = 0
                for pixels, _ in get_decoder(RLELossless).iter_buffer(
                    source,
                    decoding_plugin="pydicom",
                    rows=rows,
                    columns=cols,
                    number_of_frames=frames,
                    samples_per_pixel=1,
                    bits_allocated=ds.BitsAllocated,
                    bits_stored=ds.BitsStored,
                    pixel_representation=ds.PixelRepresentation,
                    photometric_interpretation=ds.PhotometricInterpretation,
                    pixel_keyword="PixelData",
                ):
                    decoded += 1
                    if decoded > frames or len(pixels) != frame_size:
                        raise InvalidDicom("INVALID_PIXELS")
                if decoded != frames:
                    raise InvalidDicom("INVALID_FRAMES")
            elif pixel.length != expected + expected % 2 or pixel.value_tell + pixel.length > size:
                raise InvalidDicom("INVALID_PIXELS")
            return Validated(
                size,
                frames,
                expected,
                str(ds.Modality),
                uids[0],
                uids[1],
                uids[2],
                stream_digest(source),
                external,
                str(ds.get("PatientName", "")),
                str(ds.get("PatientBirthDate", "")),
            )
    except InvalidDicom:
        raise
    except Exception:
        raise InvalidDicom("INVALID_DICOM") from None


def originals(path: Path, kind: str) -> Iterator[BinaryIO]:
    if path.stat().st_size > UPLOAD_LIMIT:
        raise InvalidDicom("UPLOAD_LIMIT")
    if kind == "dicom":
        if path.stat().st_size > INSTANCE_LIMIT:
            raise InvalidDicom("UPLOAD_LIMIT")
        with path.open("rb") as stream:
            yield stream
        return
    try:
        with zipfile.ZipFile(path) as archive:
            entries = archive.infolist()
            if not entries or len(entries) > FILE_LIMIT:
                raise InvalidDicom("ARCHIVE_LIMIT")
            total = 0
            for entry in entries:
                name = PurePosixPath(entry.filename)
                mode = entry.external_attr >> 16
                if (
                    name.is_absolute()
                    or ".." in name.parts
                    or "\\" in entry.filename
                    or ":" in entry.filename
                    or entry.is_dir()
                    or entry.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
                    or entry.flag_bits & 1
                    or stat.S_ISLNK(mode)
                    or (stat.S_IFMT(mode) not in {0, stat.S_IFREG})
                    or entry.file_size > max(entry.compress_size, 1) * 100
                ):
                    raise InvalidDicom("UNSAFE_ARCHIVE")
                if entry.file_size > INSTANCE_LIMIT:
                    raise InvalidDicom("INSTANCE_LIMIT")
                total += entry.file_size
                if total > EXPANDED_LIMIT:
                    raise InvalidDicom("ARCHIVE_LIMIT")
                # Anonymous scratch file, never a path from the archive. Keep
                # at most one instance open and spill volumes to private storage.
                scratch = (
                    tempfile.TemporaryFile(dir=str(path.parent))
                    if entry.file_size > CHUNK_SIZE
                    else BytesIO()
                )
                with scratch as staged:
                    with archive.open(entry) as source:
                        while chunk := source.read(MIB):
                            if staged.tell() + len(chunk) > entry.file_size:
                                raise InvalidDicom("INVALID_ARCHIVE")
                            staged.write(chunk)
                    if staged.tell() != entry.file_size:
                        raise InvalidDicom("INVALID_ARCHIVE")
                    staged.seek(0)
                    yield staged
    except InvalidDicom:
        raise
    except Exception:
        raise InvalidDicom("INVALID_ARCHIVE") from None


def read_upload(path: Path, kind: str, patient_id: str | None) -> list[Validated]:
    result: list[Validated] = []
    decoded = 0
    for source in originals(path, kind):
        item = validate_stream(source, patient_id)
        if result and result[0].patient_id != item.patient_id:
            raise InvalidDicom("PATIENT_MISMATCH")
        decoded += item.decoded_size
        if decoded > EXPANDED_LIMIT:
            raise InvalidDicom("PIXEL_LIMIT")
        result.append(item)
    if len({item.study_uid for item in result}) != 1:
        raise InvalidDicom("MIXED_STUDIES")
    if len({item.sop_uid for item in result}) != len(result):
        raise InvalidDicom("DUPLICATE_INSTANCE")
    return result
