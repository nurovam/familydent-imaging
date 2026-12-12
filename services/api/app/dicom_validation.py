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
from pydicom.encaps import encapsulate, generate_frames
from pydicom.pixels import get_decoder
from pydicom.uid import (
    ComputedRadiographyImageStorage,
    CTImageStorage,
    DigitalIntraOralXRayImageStorageForPresentation,
    DigitalXRayImageStorageForPresentation,
    EnhancedCTImageStorage,
    ExplicitVRLittleEndian,
    ImplicitVRLittleEndian,
    JPEGLosslessSV1,
    RLELossless,
)

MIB = 1024**2
UPLOAD_LIMIT = 1024 * MIB
CHUNK_SIZE = 4 * MIB
EXPANDED_LIMIT = 1024 * MIB
INSTANCE_LIMIT = 512 * MIB
SIDECAR_LIMIT = 64 * 1024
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
    patient_id: str | None
    patient_name: str
    birth_date: str
    identity_removed: bool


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


def check_sv1_header(frame: bytes, ds: pydicom.Dataset) -> None:
    """Check JPEG dimensions, process and predictor before invoking the native decoder."""
    if (
        len(frame) > 32 * MIB
        or not frame.startswith(b"\xff\xd8")
        or not frame.endswith((b"\xff\xd9", b"\xff\xd9\x00"))
    ):
        raise InvalidDicom("INVALID_PIXELS")
    offset = 2
    component = None
    while offset + 4 <= len(frame) and offset < MIB:
        if frame[offset] != 0xFF:
            break
        marker = frame[offset + 1]
        if marker == 0xFF:  # marker fill byte
            offset += 1
            continue
        length = int.from_bytes(frame[offset + 2 : offset + 4], "big")
        end = offset + 2 + length
        if length < 2 or end > len(frame):
            break
        data = frame[offset + 4 : end]
        if marker == 0xC3:  # SOF3, one monochrome component
            if (
                component is not None
                or len(data) != 9
                or data[5] != 1
                or not ds.BitsStored <= data[0] <= ds.BitsAllocated
                or int.from_bytes(data[1:3], "big") != ds.Rows
                or int.from_bytes(data[3:5], "big") != ds.Columns
            ):
                break
            component = data[6]
        elif marker == 0xDA:  # SOS, selection value 1, no point transform
            if (
                len(data) == 6
                and data[0] == 1
                and data[1] == component
                and data[3:] == b"\x01\x00\x00"
                and end + 2 < len(frame)
            ):
                return
            break
        elif marker not in {0xC4, 0xDD, 0xFE} and not 0xE0 <= marker <= 0xEF:
            break
        offset = end
    raise InvalidDicom("INVALID_PIXELS")


def validate_compressed(source: BinaryIO, ds: pydicom.Dataset, frames: int, frame_size: int) -> None:
    syntax = ds.file_meta.TransferSyntaxUID
    decoder = get_decoder(syntax)
    options = dict(
        rows=ds.Rows,
        columns=ds.Columns,
        samples_per_pixel=1,
        bits_allocated=ds.BitsAllocated,
        bits_stored=ds.BitsStored,
        pixel_representation=ds.PixelRepresentation,
        photometric_interpretation=ds.PhotometricInterpretation,
        pixel_keyword="PixelData",
    )
    count = 0
    try:
        for frame in generate_frames(source, number_of_frames=frames):
            count += 1
            if count > frames:
                raise InvalidDicom("INVALID_FRAMES")
            if syntax == JPEGLosslessSV1:
                check_sv1_header(frame, ds)
            pixels, _ = decoder.as_buffer(
                encapsulate([frame]),
                decoding_plugin="gdcm" if syntax == JPEGLosslessSV1 else "pydicom",
                number_of_frames=1,
                **options,
            )
            if len(pixels) != frame_size:
                raise InvalidDicom("INVALID_PIXELS")
    except InvalidDicom:
        raise
    except Exception:
        raise InvalidDicom("INVALID_PIXELS") from None
    if count != frames:
        raise InvalidDicom("INVALID_FRAMES")


def validate_stream(
    source: BinaryIO, patient_id: str | None, *, remaining: int = EXPANDED_LIMIT
) -> Validated:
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
            if external is not None:
                if not isinstance(external, str) or len(external) > 64 or not external.isprintable():
                    raise InvalidDicom("INVALID_PATIENT_ID")
                external = external if external.strip() else None
            if external and patient_id is not None and external != patient_id:
                raise InvalidDicom("PATIENT_MISMATCH")
            if str(ds.file_meta.MediaStorageSOPInstanceUID) != uids[2]:
                raise InvalidDicom("INVALID_UID")
            syntax = ds.file_meta.TransferSyntaxUID
            frames = int(ds.get("NumberOfFrames", 1))
            if syntax not in {ExplicitVRLittleEndian, ImplicitVRLittleEndian, RLELossless, JPEGLosslessSV1}:
                raise InvalidDicom("UNSUPPORTED_TRANSFER_SYNTAX")
            if ds.file_meta.MediaStorageSOPClassUID != ds.SOPClassUID:
                raise InvalidDicom("DICOM_CLASS_CONFLICT")
            if ds.SOPClassUID not in PROFILES:
                raise InvalidDicom("UNSUPPORTED_SOP_CLASS")
            if ds.Modality != PROFILES[ds.SOPClassUID]:
                raise InvalidDicom("DICOM_MODALITY_CONFLICT")
            if not 1 <= frames <= FRAME_LIMIT:
                raise InvalidDicom("FRAME_LIMIT")
            if int(ds.SamplesPerPixel) != 1 or ds.PhotometricInterpretation not in {
                "MONOCHROME1",
                "MONOCHROME2",
            }:
                raise InvalidDicom("UNSUPPORTED_COLOR")
            if (
                int(ds.BitsAllocated) not in {8, 16}
                or not 1 <= ds.BitsStored <= ds.BitsAllocated
                or ds.HighBit != ds.BitsStored - 1
                or ds.PixelRepresentation not in (0, 1)
            ):
                raise InvalidDicom("INVALID_BIT_DEPTH")
            if ds.SOPClassUID == EnhancedCTImageStorage:
                if (
                    "NumberOfFrames" not in ds
                    or len(ds.get("SharedFunctionalGroupsSequence", [])) != 1
                    or len(ds.get("PerFrameFunctionalGroupsSequence", [])) != frames
                ):
                    raise InvalidDicom("INVALID_FRAMES")
            elif frames != 1:
                raise InvalidDicom("INVALID_FRAMES")
            rows, cols = int(ds.Rows), int(ds.Columns)
            frame_size = rows * cols * int(ds.BitsAllocated) // 8
            expected = frame_size * frames
            if not (0 < rows <= 4096 and 0 < cols <= 4096) or frame_size > 24 * MIB or expected > remaining:
                raise InvalidDicom("PIXEL_LIMIT")
            # Reading ds.PixelData would materialize the complete volume. Check
            # both the declared length and the actual bytes available after the tag.
            pixel = ds.get_item(0x7FE00010, keep_deferred=True)
            if not isinstance(pixel, RawDataElement) or pixel.value_tell > size:
                raise InvalidDicom("INVALID_PIXELS")
            if syntax in {RLELossless, JPEGLosslessSV1}:
                if pixel.length != 0xFFFFFFFF:
                    raise InvalidDicom("INVALID_PIXELS")
                source.seek(pixel.value_tell)
                validate_compressed(source, ds, frames, frame_size)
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
                str(ds.get("PatientName") or ""),
                str(ds.get("PatientBirthDate") or ""),
                ds.get("PatientIdentityRemoved") == "YES",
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
            has_sidecar = False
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
                if name.suffix.lower() == ".txt":
                    if has_sidecar or entry.file_size > SIDECAR_LIMIT:
                        raise InvalidDicom("SIDECAR_LIMIT")
                    # Never open, publish or export this optional sidecar.
                    has_sidecar = True
                    continue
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
        item = validate_stream(source, patient_id, remaining=EXPANDED_LIMIT - decoded)
        if result and result[0].patient_id != item.patient_id:
            raise InvalidDicom("PATIENT_MISMATCH")
        decoded += item.decoded_size
        result.append(item)
    if not result:
        raise InvalidDicom("INVALID_DICOM")
    if len({item.study_uid for item in result}) != 1:
        raise InvalidDicom("MIXED_STUDIES")
    if len({item.sop_uid for item in result}) != len(result):
        raise InvalidDicom("DUPLICATE_INSTANCE")
    return result
