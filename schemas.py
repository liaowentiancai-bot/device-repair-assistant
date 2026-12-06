import re
import unicodedata
from datetime import datetime
from typing import Annotated, Generic, Literal, TypeVar
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints,
    model_validator,
)

from catalog import AlarmMatch, Source, normalize_code
from ingest import MAX_PDF_PAGES


MAX_BIGINT = 2**63 - 1
Role = Literal["employee", "technician", "supervisor"]
DeviceStatus = Literal[
    "operational", "fault_reported", "under_maintenance", "out_of_service", "retired"
]
ManualStatus = Literal["draft", "published", "archived"]
OrderStatus = Literal["submitted", "assigned", "in_progress", "resolved", "closed", "cancelled"]
OrderAction = Literal["assign", "reassign", "start", "resolve", "reject_resolution", "close", "cancel"]
DeviceAction = Literal["take_out_of_service", "restore", "retire"]
ManualAction = Literal["publish", "archive"]


def normalize_label(value):
    return unicodedata.normalize("NFKC", value).strip().upper() if isinstance(value, str) else value


def normalize_alarm(value):
    return normalize_code(value) if isinstance(value, str) else value


def normalize_username(value):
    if not isinstance(value, str):
        return value
    value = value.strip()
    if not value.isascii():
        raise ValueError("用户名仅允许 ASCII 字符")
    return value.lower()


def check_id(value: str) -> str:
    if int(value) > MAX_BIGINT:
        raise ValueError("ID 超出范围")
    return value


def check_url(value: str) -> str:
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value) or "\\" in value:
        raise ValueError("URL 不能包含空白、控制字符或反斜杠")
    try:
        url = urlsplit(value)
        valid_port = url.port is None or url.port > 0
        valid = url.scheme == "https" and url.hostname and valid_port and url.username is None and url.password is None
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("请输入不含账号凭据的绝对 HTTPS URL")
    return value


def parse_time(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})", value
    ):
        raise ValueError("时间必须为带时区的 RFC 3339 格式")
    if value[-1] != "Z" and (int(value[-5:-3]) > 23 or int(value[-2:]) > 59):
        raise ValueError("时区偏移超出范围")
    return datetime.fromisoformat(value)


Id = Annotated[
    str, StringConstraints(strict=True, pattern=r"^[1-9][0-9]{0,18}$"), AfterValidator(check_id)
]
ManualId = Annotated[str, StringConstraints(strict=True, pattern=r"^[a-z0-9][a-z0-9_-]{0,79}$")]
Username = Annotated[
    str, BeforeValidator(normalize_username),
    StringConstraints(strict=True, pattern=r"^[a-z0-9][a-z0-9_.-]{2,63}$"),
]
AssetCode = Annotated[
    str, BeforeValidator(normalize_label),
    StringConstraints(strict=True, pattern=r"^[A-Z0-9][A-Z0-9_-]{0,63}$"),
]
Model = Annotated[
    str, BeforeValidator(normalize_label), StringConstraints(strict=True, min_length=1, max_length=80)
]
AlarmCode = Annotated[
    str, BeforeValidator(normalize_alarm), StringConstraints(strict=True, min_length=1, max_length=32)
]
Text80 = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=80)]
Text100 = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=100)]
Text120 = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=120)]
Text200 = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=200)]
Text1000 = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=1000)]
Text2000 = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=2000)]
HttpsUrl = Annotated[
    str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=2048),
    AfterValidator(check_url),
]
PositiveInt = Annotated[int, Field(strict=True, ge=1, le=2**31 - 1)]
QueryTime = Annotated[datetime, BeforeValidator(parse_time)]


def require_valid_text(value) -> None:
    if isinstance(value, str):
        if "\x00" in value:
            raise ValueError("文本不能包含空字符")
        try:
            value.encode("utf-8")
        except UnicodeEncodeError as error:
            raise ValueError("文本必须是有效的 Unicode") from error
    elif isinstance(value, dict):
        for key, item in value.items():
            require_valid_text(key)
            require_valid_text(item)
    elif isinstance(value, list):
        for item in value:
            require_valid_text(item)


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def validate_text(cls, value):
        require_valid_text(value)
        return value

    def reject_explicit_null(self, *fields: str) -> None:
        if any(field in self.model_fields_set and getattr(self, field) is None for field in fields):
            raise ValueError("可选字段可以省略，不能显式设置为 null")


class LoginInput(Input):
    username: Username
    password: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=128)]


class PageQuery(Input):
    page: int = Field(1, ge=1, le=10_000)
    page_size: int = Field(20, ge=1, le=100)


class DeviceQuery(PageQuery):
    status: DeviceStatus | None = None
    model: Model | None = None
    asset_code: AssetCode | None = None


class ManualQuery(PageQuery):
    status: ManualStatus | None = None
    model: Model | None = None
    version: Text80 | None = None


class OrderQuery(PageQuery):
    status: OrderStatus | None = None
    device_id: Id | None = None
    reporter_id: Id | None = None
    assignee_id: Id | None = None
    created_from: QueryTime | None = None
    created_before: QueryTime | None = None

    @model_validator(mode="after")
    def validate_range(self):
        if self.created_from and self.created_before and self.created_from >= self.created_before:
            raise ValueError("created_from 必须早于 created_before")
        return self


class DeviceCreate(Input):
    asset_code: AssetCode
    name: Text120
    model: Model
    location: Text120


class DevicePatch(Input):
    expected_version: PositiveInt
    name: Text120 | None = None
    location: Text120 | None = None

    @model_validator(mode="after")
    def validate_change(self):
        self.reject_explicit_null("name", "location")
        if not self.model_fields_set.intersection({"name", "location"}):
            raise ValueError("请提供设备名称或现场位置")
        return self


class DeviceTransition(Input):
    expected_version: PositiveInt
    action: DeviceAction


class AlarmEntry(Input):
    code: AlarmCode
    summary: Text2000
    keywords: list[Text100]
    page: PositiveInt
    pdf_page: PositiveInt | None = None
    reference_url: HttpsUrl | None = None
    excerpt: Text1000 | None = None


class ManualCreate(Input):
    id: ManualId
    title: Text200
    model: Model
    version: Text80
    url: HttpsUrl
    alarms: list[AlarmEntry] = Field(max_length=500)

    @model_validator(mode="after")
    def unique_alarms(self):
        if len({entry.code for entry in self.alarms}) != len(self.alarms):
            raise ValueError("同一手册内的报警码不能重复")
        return self


class ManualTransition(Input):
    expected_status: ManualStatus
    action: ManualAction


class PdfImportInput(Input):
    manual_id: ManualId
    title: Text200
    model: Model
    version: Text80
    start_page: int = Field(ge=1, le=2**31 - 1)
    end_page: int = Field(ge=1, le=2**31 - 1)
    original_url: HttpsUrl | None = None

    @model_validator(mode="after")
    def validate_page_range(self):
        if not 1 <= self.end_page - self.start_page + 1 <= MAX_PDF_PAGES:
            raise ValueError(f"页码区间必须包含 1 到 {MAX_PDF_PAGES} 页")
        return self


class AskInput(Input):
    manual_id: ManualId
    question: Text1000


class SearchInput(Input):
    manual_id: ManualId
    alarm_code: AlarmCode | None = None
    description: Text1000 | None = None

    @model_validator(mode="after")
    def validate_term(self):
        self.reject_explicit_null("alarm_code", "description")
        if self.alarm_code is None and self.description is None:
            raise ValueError("请填写报警码或现象描述")
        return self


class DraftInput(Input):
    manual_id: ManualId
    alarm_code: AlarmCode
    observation: Text1000


class OrderCreate(Input):
    device_id: Id
    title: Text120
    observation: Text1000
    description: Text2000
    manual_id: ManualId | None = None
    alarm_code: AlarmCode | None = None

    @model_validator(mode="after")
    def validate_reference(self):
        if (self.manual_id is None) != (self.alarm_code is None):
            raise ValueError("手册 ID 和报警码必须同时提供或同时为空")
        return self


class OrderTransition(Input):
    action: OrderAction
    expected_version: PositiveInt
    assignee_id: Id | None = None
    note: Text1000 | None = None

    @model_validator(mode="after")
    def validate_action(self):
        self.reject_explicit_null("assignee_id", "note")
        requires_assignee = self.action in {"assign", "reassign"}
        if requires_assignee != (self.assignee_id is not None):
            raise ValueError("仅指派和改派动作需要填写维修员 ID")
        if self.action in {"reassign", "resolve", "reject_resolution", "close", "cancel"} and self.note is None:
            raise ValueError("这个动作需要填写备注")
        return self


class Token(BaseModel):
    access_token: str
    token_type: Literal["bearer"]
    expires_in: int


class Technician(BaseModel):
    id: Id
    display_name: str


class User(Technician):
    username: str
    role: Role
    is_active: bool


class Device(BaseModel):
    id: Id
    asset_code: str
    name: str
    model: str
    location: str
    status: DeviceStatus
    version: int
    created_at: datetime
    updated_at: datetime


class Manual(BaseModel):
    id: ManualId
    title: str
    model: str
    version: str
    url: str
    status: ManualStatus
    created_at: datetime
    updated_at: datetime


class ManualDetail(Manual):
    alarms: list[AlarmEntry]


class PdfImport(BaseModel):
    manual: Manual
    entries: int
    sha256: str
    start_page: int
    end_page: int


class Draft(BaseModel):
    manual_id: ManualId
    alarm_code: str
    observation: str
    title: str
    description: str
    generation: Literal["template"]
    source: Source


class SearchResult(BaseModel):
    mode: Literal["exact", "description"]
    matches: list[AlarmMatch]


class WorkOrder(BaseModel):
    id: Id
    device_id: Id
    reporter_id: Id
    assignee_id: Id | None
    manual_id: ManualId | None
    alarm_code: str | None
    title: str
    observation: str
    description: str
    status: OrderStatus
    version: int
    source: Source | None
    created_at: datetime
    updated_at: datetime
    ended_at: datetime | None


class WorkOrderLog(BaseModel):
    id: Id
    work_order_id: Id
    order_version: int
    actor_id: Id
    action: OrderAction | Literal["create"]
    from_status: OrderStatus | None
    to_status: OrderStatus
    from_assignee_id: Id | None
    to_assignee_id: Id | None
    note: str | None
    created_at: datetime


Item = TypeVar("Item")


class Page(BaseModel, Generic[Item]):
    items: list[Item]
    page: int
    page_size: int
    total: int
