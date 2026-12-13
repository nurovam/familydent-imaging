import re
from datetime import date
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class PatientSearch(Input):
    q: str = Field(max_length=160)


class DirectorySearch(Input):
    q: str = Field(max_length=254)


class ManagedAccount(BaseModel):
    id: UUID
    email: str
    display_name: str
    role: Literal["doctor", "imaging_staff", "platform_admin"]
    active: bool
    enrolled: bool
    recovering: bool


class AccountPage(BaseModel):
    items: list[ManagedAccount]
    total: int
    limit: int
    offset: int


class PatientContacts(Input):
    phone: str | None = Field(max_length=32)
    referring_doctor_id: UUID | None
    referring_clinic_id: UUID | None

    @field_validator("phone")
    @classmethod
    def normalize_phone(cls, value: str | None):
        if not value:
            return None
        number = re.sub(r"[() -]", "", value)
        if not re.fullmatch(r"\+?[0-9]{7,15}", number):
            raise ValueError("Invalid contact phone")
        return number


class PatientInput(PatientContacts):
    phone: str | None = Field(default=None, max_length=32)
    referring_doctor_id: UUID | None = None
    referring_clinic_id: UUID | None = None
    birth_date: date
    display_name: str = Field(min_length=1, max_length=160)


class PatientSummary(BaseModel):
    id: UUID
    display_name: str
    local_identifier: str
    birth_date: date | None


class PatientDetails(PatientSummary):
    phone: str | None
    referring_doctor_id: UUID | None
    referring_clinic_id: UUID | None


class PatientPage(BaseModel):
    items: list[PatientSummary]
    total: int
    limit: int
    offset: int


class AssignmentInput(Input):
    doctor_id: UUID
    clinic_id: UUID


class StudyInput(Input):
    patient_id: UUID
    title: str = Field(min_length=1, max_length=200)
    modality: Literal["CBCT", "OPG", "IO", "CT", "DX", "CR"]
    assign_referral: AssignmentInput | None = None


class ClinicInput(Input):
    name: str = Field(min_length=1, max_length=160)


class UserInput(Input):
    email: str = Field(min_length=3, max_length=254)
    display_name: str = Field(min_length=1, max_length=160)
    role: Literal["doctor", "imaging_staff"]
    password: SecretStr = Field(min_length=12, max_length=128)
    clinic_id: UUID | None = None

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str):
        value = value.lower()
        if value.count("@") != 1 or not all(value.split("@")) or any(c.isspace() for c in value):
            raise ValueError("Invalid email")
        return value


class AccountResponse(BaseModel):
    id: UUID
    display_name: str
    role: Literal["doctor", "imaging_staff", "platform_admin"]
    csrf_token: str


class StudySummary(BaseModel):
    id: UUID
    patient_id: UUID
    local_identifier: str
    display_name: str
    title: str
    modality: str
    state: Literal["REGISTERED", "READY", "BLOCKED"]
    created_at: str


class StudyPage(BaseModel):
    items: list[StudySummary]
    total: int
    limit: int
    offset: int
