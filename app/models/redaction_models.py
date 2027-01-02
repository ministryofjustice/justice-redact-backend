from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


# Keep numbering within JavaScript's safe integer range.
MAX_IMAGE_AREA_NUMBER = 9_007_199_254_740_991

ImageAreaNumber = Annotated[
    int,
    Field(strict=True, ge=1, le=MAX_IMAGE_AREA_NUMBER),
]


class TextRedactionDecision(BaseModel):
    kind: Literal["text"]
    pageNumber: int
    itemId: str
    start: int
    end: int
    text: str
    action: Literal["redact"]
    source: Literal["manual"]
    redactionGroupId: str | None = None


class TableRedactionDecision(BaseModel):
    kind: Literal["table_cell"]
    pageNumber: int
    tableId: str
    cellId: str
    start: int
    end: int
    text: str
    action: Literal["redact"]
    source: Literal["manual"]
    redactionGroupId: str | None = None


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


class PaddedImageAreaRect(BaseModel):
    """
    Image-relative Review geometry extending into the drawing padding.

    Preserve the rendered image dimensions at creation so that the
    original padding distances can be restored after resizing.
    """

    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        allow_inf_nan=False,
    )

    x0: float
    y0: float
    x1: float
    y1: float

    drawnWidth: float = Field(gt=0)
    drawnHeight: float = Field(gt=0)

    @model_validator(mode="after")
    def validate_drawing(self):
        # Allow negligible rounding at the 20px boundary.
        maximum_padding = 20 + 1e-7

        if max(
            -self.x0 * self.drawnWidth,
            -self.y0 * self.drawnHeight,
            (self.x1 - 1) * self.drawnWidth,
            (self.y1 - 1) * self.drawnHeight,
        ) > maximum_padding:
            raise ValueError(
                "Image redaction exceeds the permitted drawing padding"
            )

        # The strict image rectangle rejects empty intersections,
        # reversed coordinates and areas entirely outside the image.
        self.pdf_rect()

        return self

    def pdf_rect(self) -> ImageAreaRect:
        """Return the positive intersection with the original image."""

        return ImageAreaRect(
            x0=max(0.0, self.x0),
            y0=max(0.0, self.y0),
            x1=min(1.0, self.x1),
            y1=min(1.0, self.y1),
        )


class ImageAreaRedactionDecision(BaseModel):
    """One independently persisted partial-image redaction."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["image_area"]
    pageNumber: int = Field(ge=1)
    imageId: str = Field(min_length=1, max_length=512)
    areaId: str = Field(min_length=1, max_length=128)
    areaNumber: ImageAreaNumber | None = None
    rect: ImageAreaRect | PaddedImageAreaRect
    action: Literal["redact"]
    source: Literal["manual"]

    def pdf_rect(self) -> ImageAreaRect:
        """Resolve the image-only geometry for PDF application."""

        if isinstance(self.rect, PaddedImageAreaRect):
            return self.rect.pdf_rect()

        return self.rect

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


class ApplyRedactionsRequest(BaseModel):
    documentId: str
    decisions: list[RedactionDecision]
    expectedRevision: int


class SaveRedactionDecisionsRequest(BaseModel):
    documentId: str
    decisions: list[RedactionDecision]
    expectedRevision: int
    imageAreaCounters: dict[str, ImageAreaNumber] | None = None
