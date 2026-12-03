from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


# Keep numbering within JavaScript's safe integer range.
MAX_IMAGE_AREA_NUMBER = 9_007_199_254_740_991

ImageAreaNumber = Annotated[
    int,
    Field(strict=True, ge=1, le=MAX_IMAGE_AREA_NUMBER),
]


REVIEW_OFFSET_ENCODING = "utf16-v1"
MAX_TEXT_OFFSET = 9_007_199_254_740_991

TextStartOffset = Annotated[
    int,
    Field(strict=True, ge=0, le=MAX_TEXT_OFFSET),
]

TextEndOffset = Annotated[
    int,
    Field(strict=True, gt=0, le=MAX_TEXT_OFFSET),
]


def validate_utf16_decision_range(
    start: int,
    end: int,
    text: str,
) -> None:
    if end <= start:
        raise ValueError("INVALID_TEXT_DECISION_RANGE")

    try:
        utf16_length = (
            len(text.encode("utf-16-le")) // 2
        )
    except UnicodeEncodeError:
        raise ValueError(
            "INVALID_TEXT_DECISION_UNICODE"
        ) from None

    if utf16_length != end - start:
        raise ValueError(
            "TEXT_DECISION_UTF16_LENGTH_MISMATCH"
        )


class TextRedactionDecision(BaseModel):
    kind: Literal["text"]
    pageNumber: int
    itemId: str
    start: TextStartOffset
    end: TextEndOffset
    text: str
    action: Literal["redact"]
    source: Literal["manual"]
    redactionGroupId: str | None = None

    offsetEncoding: Literal["utf16-v1"] | None = None

    @model_validator(mode="after")
    def validate_text_range(self):
        if self.offsetEncoding == REVIEW_OFFSET_ENCODING:
            validate_utf16_decision_range(
                self.start,
                self.end,
                self.text,
            )

        return self


class TableRedactionDecision(BaseModel):
    kind: Literal["table_cell"]
    pageNumber: int
    tableId: str
    cellId: str
    start: TextStartOffset
    end: TextEndOffset
    text: str
    action: Literal["redact"]
    source: Literal["manual"]
    redactionGroupId: str | None = None

    offsetEncoding: Literal["utf16-v1"] | None = None

    @model_validator(mode="after")
    def validate_text_range(self):
        if self.offsetEncoding == REVIEW_OFFSET_ENCODING:
            validate_utf16_decision_range(
                self.start,
                self.end,
                self.text,
            )

        return self


class ImageRedactionDecision(BaseModel):
    kind: Literal["image"]
    pageNumber: int
    imageId: str
    action: Literal["redact"]
    source: Literal["manual"]


class ImageAreaRect(BaseModel):
    """Normalized rectangle relative to an image's PDF bounding box."""

    model_config = ConfigDict(extra="forbid")

    x0: float = Field(ge=0, le=1, allow_inf_nan=False)
    y0: float = Field(ge=0, le=1, allow_inf_nan=False)
    x1: float = Field(ge=0, le=1, allow_inf_nan=False)
    y1: float = Field(ge=0, le=1, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_positive_area(self):
        if self.x0 >= self.x1 or self.y0 >= self.y1:
            raise ValueError(
                "Image area must have positive width and height"
            )
        return self


class ImageAreaRedactionDecision(BaseModel):
    """One independently persisted partial-image redaction."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["image_area"]
    pageNumber: int = Field(ge=1)
    imageId: str = Field(min_length=1, max_length=512)
    areaId: str = Field(min_length=1, max_length=128)
    areaNumber: ImageAreaNumber | None = None
    rect: ImageAreaRect
    action: Literal["redact"]
    source: Literal["manual"]

    @field_validator("imageId", "areaId")
    @classmethod
    def validate_nonblank_identifier(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Image identifiers cannot be blank")
        return value


class PageDecision(BaseModel):
    kind: Literal["page"]
    pageNumber: int
    action: Literal["exempt", "delete"]
    source: Literal["manual"]


RedactionDecision = (
    TextRedactionDecision
    | TableRedactionDecision
    | ImageRedactionDecision
    | ImageAreaRedactionDecision
    | PageDecision
)


def require_versioned_text_decisions(decisions) -> None:
    for decision in decisions:
        if isinstance(
            decision,
            (TextRedactionDecision, TableRedactionDecision),
        ):
            if decision.offsetEncoding != REVIEW_OFFSET_ENCODING:
                raise ValueError(
                    "UNVERSIONED_TEXT_REDACTION_DECISION"
                )


class ApplyRedactionsRequest(BaseModel):
    documentId: str
    decisions: list[RedactionDecision]
    expectedRevision: int

    @model_validator(mode="after")
    def validate_offset_contract(self):
        require_versioned_text_decisions(self.decisions)
        return self


class SaveRedactionDecisionsRequest(BaseModel):
    documentId: str
    decisions: list[RedactionDecision]
    expectedRevision: int
    imageAreaCounters: dict[str, ImageAreaNumber] | None = None

    @model_validator(mode="after")
    def validate_offset_contract(self):
        require_versioned_text_decisions(self.decisions)
        return self
