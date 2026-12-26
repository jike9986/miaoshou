from __future__ import annotations
from typing import Any, Literal
from pydantic import Field, field_validator
from schemas.common import CamelModel
ImageSource = Literal["main", "detail", "sku"]
ImageSize = Literal["1:1", "16:9", "9:16"]
GroupColor = Literal["slate", "rose", "amber", "emerald", "sky", "violet"]
WordAction = Literal["add", "remove", "import", "remove-many", "clear", "enable", "disable"]
WordCategory = Literal["remove"]
class ConnectRequest(CamelModel):
    accountId: str | None = None
    studentOperatorId: str | None = None
    name: str | None = Field(default=None, max_length=60)
    appId: str | None = Field(default=None, max_length=256)
    appSecret: str | None = Field(default=None, max_length=512)
    save: bool = True
    autoScan: bool = True
class ClaimRequest(CamelModel):
    targetShopId: str
    accountId: str | None = None
    markCollected: bool = True
class AssignSiteItemsRequest(CamelModel):
    targetShopId: str
    accountId: str | None = None
    maxItems: int = Field(default=200, ge=1, le=1000)
class CategoryTarget(CamelModel):
    categoryId: str | None = None
    cid: str | None = None
    name: str | None = Field(default=None, max_length=255)
    groupId: str | None = None
    group: str | None = Field(default=None, max_length=64)
class ProductPatch(CategoryTarget):
    title: str | None = None
    expectedRevision: int | None = None
class ProductQualityReviewRequest(CamelModel):
    weightKg: float = Field(gt=0, le=1000)
    packageLength: float = Field(gt=0, le=10000)
    packageWidth: float = Field(gt=0, le=10000)
    packageHeight: float = Field(gt=0, le=10000)
    source: str = Field(min_length=1, max_length=120)
    evidence: str = Field(min_length=3, max_length=1000)
    expectedRevision: int = Field(ge=1)
    @field_validator("source", "evidence", mode="before")
    @classmethod
    def trim_review_text(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value
class BatchCategoryRequest(CategoryTarget):
    ids: list[str] = Field(default_factory=list)
class BatchDeleteRequest(CamelModel):
    ids: list[str] = Field(default_factory=list)
class BatchClaimRequest(CamelModel):
    keys: list[str] = Field(default_factory=list)
    targetShopId: str = ""
    accountId: str | None = None
    claimed: bool = True
class GroupCreate(CamelModel):
    name: str = Field(max_length=64)
    color: GroupColor | None = None
    sort: int | None = Field(default=None, ge=0, le=999)
class GroupPatch(CamelModel):
    name: str | None = Field(default=None, max_length=64)
    color: GroupColor | None = None
    sort: int | None = Field(default=None, ge=0, le=999)
class CategorySyncRequest(CamelModel):
    site: str | None = None
    accountId: str | None = None
    rootCid: str | None = None
class ImageItem(CamelModel):
    productId: str | None = None
    detailId: str | None = None
    source: ImageSource
    url: str | None = None
    imageBase64: str | None = None
    size: ImageSize | None = None
    action: Literal["keep", "translate"] | None = None
class ImageTranslateRequest(CamelModel):
    batchId: str | None = Field(default=None, max_length=32)
    size: ImageSize = "1:1"
    retryOcr: bool = False
    items: list[ImageItem] = Field(default_factory=list)
class PublishItem(CamelModel):
    warehouseId: str | None = None
    detailId: str | None = None
    shopId: str | None = None
class PublishRequest(CamelModel):
    items: list[PublishItem] = Field(default_factory=list)
    shopId: str
    accountId: str | None = None
    template: str | None = None
    exchangeRate: str | float | None = None
    language: str | None = None
    allowMismatch: bool = False
    confirmUnverifiedSpecifications: bool = False
    confirm: bool = False
    claimOnly: bool = False
    titles: dict[str, str] = Field(default_factory=dict)
    scheduleId: str | None = None
    batchId: str | None = None
class CommonBoxPushRequest(CamelModel):
    items: list[PublishItem] = Field(default_factory=list)
    accountId: str | None = None
class ScheduleTarget(CamelModel):
    shopId: str
    template: str = ""
class ScheduleCreate(CamelModel):
    name: str | None = Field(default=None, max_length=120)
    enabled: bool = True
    accountId: str
    shopId: str
    template: str
    frequency: str = "daily"
    days: list[int] = Field(default_factory=list)
    dayOfMonth: list[int] = Field(default_factory=list)
    startDate: str = ""
    endDate: str = ""
    time: str = "09:00"
    perRun: int = Field(default=10, ge=1, le=2000)
    selectedProductIds: list[str] = Field(default_factory=list)
    plannedRuns: int | None = Field(default=None, ge=1, le=180)
    claimOnly: bool = False
    targets: list[ScheduleTarget] = Field(default_factory=list)
class SchedulePatch(CamelModel):
    name: str | None = Field(default=None, max_length=120)
    enabled: bool | None = None
    accountId: str | None = None
    shopId: str | None = None
    template: str | None = None
    frequency: str | None = None
    days: list[int] | None = None
    dayOfMonth: list[int] | None = None
    startDate: str | None = None
    endDate: str | None = None
    time: str | None = None
    perRun: int | None = Field(default=None, ge=1, le=2000)
    selectedProductIds: list[str] | None = None
    plannedRuns: int | None = Field(default=None, ge=1, le=180)
    claimOnly: bool | None = None
    targets: list[ScheduleTarget] | None = None
class WordRequest(CamelModel):
    action: WordAction
    word: str | None = Field(default=None, max_length=64)
    words: list[str] | None = None
    site_scope: str | None = Field(default=None, max_length=8)
    source_url: str | None = Field(default=None, max_length=512)
    rule_version: str | None = Field(default=None, max_length=64)
    category: WordCategory = "remove"
    mode: Literal["append", "replace"] = "append"
    confirm: bool = False
class UpdateRequest(CamelModel):
    url: str
    sha256: str
    restart: bool = True
class SettingPatch(CamelModel):
    securityReadOnly: bool | None = None
    publishEnabled: bool | None = None
    uiLastView: str | None = None
class TemplateRequest(CamelModel):
    template: dict[str, Any]
class PricePreviewRequest(CamelModel):
    purchaseCny: Any = None
    weightKg: Any = None
    templateName: str | None = Field(
        default=None, description="用哪套模板；空则按四级兜底取当前选中")
    rate: Any = Field(default=None, description="CNY→站点币种汇率；空则走兜底汇率")
    site: str | None = Field(default=None, description="站点代码，仅用于回显")
    accountId: str | None = Field(default=None, description="按哪个账号的选中记录兜底")
    template: dict[str, Any] | None = Field(
        default=None,
        description="直接给一份模板参数（界面未保存的编辑值），优先于 templateName")
class ProcessRequest(CamelModel):
    shopId: str = ""
    targetShopId: str | None = None
    commonCollectBoxDetailId: str | None = None
    accountId: str | None = None
    language: str | None = None
    groupId: str | None = None
    template: str | None = None
    exchangeRate: str | float | None = None
    save: bool = True
    processImages: bool = False
    mainImageCount: int = Field(default=5, ge=0, le=9)
    skuImageCount: int = Field(default=0, ge=0, le=9)
    detailImageCount: int = Field(default=0, ge=0, le=9)
    allowTitleReview: bool = False
    allowImageReview: bool = False
    skipImageReview: bool = False
    itemConcurrency: int = Field(default=5, ge=1, le=5)
class CustomCategoryRequest(CamelModel):
    name: str | None = None
    oldName: str | None = None
class BatchCreateRequest(CamelModel):
    accountId: str | None = None
    shopId: str = ""
    detailIds: list[str] = Field(default_factory=list)
    settings: dict[str, Any] = Field(default_factory=dict)
class BatchControlRequest(CamelModel):
    action: str = ""
class BatchRetryRequest(CamelModel):
    allowUnknown: bool = False
class ProductImagesPatch(CamelModel):
    imgUrls: list[str] | None = None
    notes: str | None = None
    skuPropertyList: list[dict[str, Any]] | None = None
    confirm: bool = False
    expectedRevision: int | None = None
