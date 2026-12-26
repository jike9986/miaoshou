// api.md §0.1 命名与类型 / §0.4 分页 / §0.5 错误信封
// 与后端契约一一对应：camelCase 字段、id 为字符串、*At 为 Unix 秒（浮点）、
// 金额为字符串十进制（"12.34"）、可空字段始终出现（无值为 null）。

/* ================================================================== *
 * 通用信封
 * ================================================================== */

/** 分页信封（api.md §0.4） */
export interface Page<T> {
  items: T[];
  page: number;
  pageSize: number;
  total: number;
  hasMore: boolean;
}

/** 错误码（api.md §0.5 全局错误码 + 各接口特有码 + 客户端归一化码） */
export type KnownApiErrorCode =
  // 全局
  | "VALIDATION_ERROR"
  | "BAD_JSON"
  | "AUTH_REQUIRED"
  | "TOKEN_INVALID"
  | "FORBIDDEN_ORIGIN"
  | "READ_ONLY_MODE"
  | "NOT_FOUND"
  | "CONFLICT_BUSY"
  | "REVISION_CONFLICT"
  | "DUPLICATE_NAME"
  | "UNPROCESSABLE"
  | "RATE_LIMITED"
  | "INTERNAL_ERROR"
  | "UPSTREAM_ERROR"
  | "UPSTREAM_UNKNOWN_RESULT"
  | "UPSTREAM_RATE_LIMIT"
  | "UPSTREAM_TIMEOUT"
  // 采集箱 / 仓库
  | "ALREADY_CLAIMED"
  | "CARRIER_UNAVAILABLE"
  | "CATEGORY_NOT_LEAF"
  // 图片
  | "IMAGE_TOO_LARGE"
  | "IMAGE_BUDGET_EXCEEDED"
  | "RETRY_UNSAFE"
  | "RESULT_FILE_MISSING"
  // 发布
  | "CONFIRM_REQUIRED"
  | "PUBLISH_DISABLED"
  | "SITE_LANGUAGE_MISMATCH"
  | "TEMPLATE_INVALID"
  | "SHOP_NOT_IN_ACCOUNT"
  // 词库
  | "DUPLICATE_WORD"
  | "WORD_CONFLICT"
  | "WORD_LIMIT_EXCEEDED"
  // 系统
  | "DIGEST_MISMATCH"
  | "UPDATE_IN_PROGRESS"
  // 客户端侧归一化
  | "NETWORK_ERROR"
  | "TIMEOUT"
  | "ABORTED"
  | "BAD_RESPONSE"
  | "BOOT_MISSING";

export type ApiErrorCode = KnownApiErrorCode | (string & {});

/** 错误信封（api.md §0.5） */
export interface ApiErrorPayload {
  code: ApiErrorCode;
  message: string;
  details: Record<string, unknown> | null;
  requestId: string | null;
}

export interface ApiErrorEnvelope {
  error: ApiErrorPayload;
}

/* ================================================================== *
 * 认证 / 账号（api.md §1）
 * ================================================================== */

export type AccountStatus = "active" | "disabled" | "invalid";

export interface Account {
  id: string;
  name: string;
  /** Teacher-visible owner of this shared Miaoshou account. */
  ownerOperatorId?: string | null;
  /** 最后绑定这个账号的操作员（管理员可见；2026-12-26 用于「只看我的」过滤）。 */
  boundByOperatorId?: string | null;
  appIdHint: string;
  site: string | null;
  isDefault: boolean;
  status: AccountStatus | string;
  lastVerifiedAt: number | null;
}

/** api.md §1.1 响应 */
export interface AuthConnectResult {
  connected: boolean;
  accountId: string | null;
  connectionName: string | null;
  appIdHint: string | null;
  secretHint: string | null;
  site: string | null;
  shopsCount: number;
  autoScan: boolean;
  lastVerifiedAt: number | null;
  shops: Shop[];
}

export interface AuthConnectRequest {
  accountId?: string | null;
  /** Shared deployment: a teacher/admin connects this Miaoshou account for one student. */
  studentOperatorId?: string;
  name?: string | null;
  appId?: string;
  appSecret?: string;
  save?: boolean;
  autoScan?: boolean;
}

export interface ApiLimits {
  mainLimit: number;
  detailLimit: number;
  detailHardLimit: number;
  concurrency: number;
  collectBoxMaxItems: number;
}

/** api.md §1.2 响应 */
export interface AuthStatus {
  connected: boolean;
  accountId: string | null;
  connectionName: string | null;
  appIdHint: string | null;
  readOnly: boolean;
  publishEnabled: boolean;
  accounts: Account[];
  languages: string[];
  serverVersion: string;
  dataDir: string;
  limits: ApiLimits;
}

/* ================================================================== *
 * 店铺（api.md §2）
 * ================================================================== */

export interface Shop {
  shopId: string;
  name: string;
  site: string;
  siteName: string;
  languages: string[];
  status: string;
  syncedAt?: number | null;
}

export interface ShopsResponse {
  accountId: string;
  accountName: string;
  shops: Shop[];
  siteLanguages: Record<string, string[]>;
  siteNames: Record<string, string>;
  degraded: boolean;
}

/* ================================================================== *
 * 采集箱（api.md §3）
 * ================================================================== */

export type CollectBoxStatus = "notPublished" | "published" | "all";
export type EditModel = "shop" | "site";

export interface CollectBoxItem {
  key: string;
  detailId: string;
  shopId: string;
  shopName: string;
  site: string;
  title: string;
  imageUrl: string | null;
  sourceId: string | null;
  /**
   * 公共采集箱明细 ID（2026-11-21）。
   *
   * 货源链接的唯一可靠来源：店铺侧 `shop_detail` 返回的 26 个字段里
   * 没有任何 1688 信息（实测递归扫描 0 命中），但
   * `common_box_detail(id)` 的 `sourceList[0].sourceItemUrl` 100% 有真链接。
   *
   * 这个 ID 只在采集箱列表行里，所以处理时要带进 process 请求。
   */
  commonCollectBoxDetailId?: string | null;
  status: string;
  editModel: EditModel | string;
  inWarehouse: boolean;
  hasDraftIn: string[];
}

export interface CollectBoxPage extends Page<CollectBoxItem> {
  scannedAt: number | null;
  degraded: boolean;
}

export interface SkuAttrValue {
  attrValueId: string;
  attrValue: string;
  imgUrl: string | null;
}

export interface SkuProperty {
  attrName: string;
  attrValueList: SkuAttrValue[];
}

export interface Sku {
  skuKey: string;
  price: string;
  priceIncludeVat: string;
  stock: number;
  weight: string;
  isDelete: string;
}

export interface PriceRange {
  min: string;
  max: string;
  currency: string;
}

export interface PackageDimensions {
  length: number;
  width: number;
  height: number;
}

export type DiagnosticSeverity = "error" | "warning" | "info";

export interface Diagnostic {
  severity: DiagnosticSeverity;
  code: string;
  message: string;
}

/** api.md §3.2 响应 */
export interface CollectBoxDetail {
  detailId: string;
  shopId: string;
  mode: EditModel | string;
  ossMd5: string;
  editModel: EditModel | string;
  title: string;
  site: string;
  cid: string | null;
  categoryPath: string | null;
  language: string | null;
  images: string[];
  imageCount: number;
  detailImages: string[];
  skuCount: number;
  skuProperties: SkuProperty[];
  skus: Sku[];
  purchasePrice: PriceRange | null;
  weight: string | null;
  packageDimensions: PackageDimensions | null;
  sizeChartUrl: string | null;
  notes: string | null;
  diagnostics: Diagnostic[];
  readyToProcess: boolean;
  inWarehouse: boolean;
  warehouseId: string | null;
}

/**
 * api.md §3 附加：POST /collect-box/{detailId}/process
 * 与 server/schemas/requests.py 的 ProcessRequest 一一对应（唯一入仓入口）。
 */
export interface ProcessCollectRequest {
  /** 来源店铺。site 模式商品（还没分配店铺）传空串 */
  shopId: string;
  /**
   * site 模式商品的兜底店铺（2026-11-21）。
   *
   * 负责人的要求：「自动化处理不能默认给他选择一个店铺吗」。
   *
   * 妙手采集箱里的商品分两种：已分配到店铺的（shopId 有值），和只采集到
   * 采集箱、还没分配店铺的（site 模式，shopId 为空）。后者原来没法处理。
   *
   * `shopId` 为空而这里有值时，后端会先 `claim_to_shop` 把商品认领到这家店，
   * 再正常入库。实测有效：认领后 editModel 从 site 变 shop，后续流程不变。
   */
  targetShopId?: string | null;
  /** 公共采集箱明细 ID —— 货源链接的唯一来源（见 CollectBoxItem 注释） */
  commonCollectBoxDetailId?: string | null;
  accountId?: string | null;
  /** 翻译目标语言，留空则不翻译 */
  language?: string | null;
  /** 入库后落到哪个自定义分组，null = 不分组 */
  groupId?: string | null;
  /** 定价模板名，null = 不重算价格 */
  template?: string | null;
  /** 汇率，字符串或数字；留空则后端用默认值 */
  exchangeRate?: string | number | null;
  /** false = 只预览（后端 rollback），true = 真正写库 */
  save?: boolean;
  /** 是否提交图片翻译（老版 process_images）。不传＝不处理 */
  processImages?: boolean;
  /** 每件提交几张主图去翻译 */
  mainImageCount?: number;
  /** 每件提交几张 SKU 图去翻译，0 = 跳过 */
  skuImageCount?: number;
  /** 每件提交几张详情图去翻译，0 = 跳过 */
  detailImageCount?: number;
  /** 跳过主图 OCR 复核闸门（批量无人值守入仓用） */
  skipImageReview?: boolean;
  /** 放行主图 OCR「待复核」但不跳过 OCR（批量用：仍按 OCR 剔除无中文/重复图） */
  allowImageReview?: boolean;
  /** 放行标题复核词但不阻断（批量用） */
  allowTitleReview?: boolean;
  /** 本批次图片后台线程并发上限（与「并行件数」一致，最高 5） */
  itemConcurrency?: number;
}

/** 图片翻译提交结果：submitted 才是真的提交了几张，不是商品有几张图 */
export interface ProcessImagesResult {
  requested: number;
  submitted: number;
  failed: number;
  jobs: Array<{ id?: string; status?: string; source?: string }>;
  batchId?: string;
  reason?: string;
  /** 图片翻译整体转后台异步时为 true（文字/价格已成功，图片在后台翻） */
  queued?: boolean;
  /** OCR、翻译及妙手草稿写回均已结束；零张需翻译图片也能完成。 */
  completed?: boolean;
}

/** POST /collect-box/{detailId}/process 响应（server/api/collect_box.py: process） */
/**
 * 入库时「产品标准」自动修复报告（后端 warehouse_service 产出）。
 *
 * 后端在真正落库前会跑 product_standard.validate → repair → 再 validate：
 *   · before：修之前发现的问题（如「售价低于标准(3条SKU)」「缺包裹尺寸」）
 *   · fixes ：实际自动修了什么（如「价格+2MYR(3条)」「补包裹尺寸(33,22,12)」）
 *   · after ：修完仍存在的问题（空数组=已修好）
 *   · error ：修复器本身异常（不阻断入库，但要让人知道没校验过）
 *
 * 不展示这个报告，操作者就看不到「入库时价格被自动改过」「重量被压到上限」，
 * 那 730 行的校验器对用户等于不存在。
 */
export interface StandardRepairReport {
  before?: string[];
  fixes?: string[];
  after?: string[];
  error?: string;
}

/**
 * 批量认领 site 模式商品的结果。
 *
 * 对应 `POST /collect-box/site/assign`。软件启动时会主动调一次，
 * 把「还没分配到店铺」的采集箱商品一次性分好。
 */
export interface AssignSiteItemsResult {
  /** 成功认领件数 */
  claimed: number;
  /** 失败件数 */
  failed: number;
  /** 未处理件数（超过 maxItems 上限的部分） */
  skipped: number;
  /** 扫描到的 site 商品总数 */
  total: number;
  /** 认领到哪个店铺 */
  targetShopId: string;
  /** 失败原因（最多前 10 条，够定位问题又不刷屏） */
  errors: string[];
}

export interface ProcessCollectResult {
  saved: boolean;
  product: Product & {
    draftSaved?: boolean;
    draftVerified?: boolean;
    /** 后端 product_standard 标记：数据缺失必须重新采集，不能靠猜 */
    needsRecollect?: boolean;
    needsRecollectReason?: string;
  };
  images?: ProcessImagesResult | null;
  /** 入库时产品标准的自动修复记录 */
  standardRepair?: StandardRepairReport | null;
}

export interface AutomationRunItemRecord {
  id: string;
  key: string;
  detailId: string;
  shopId: string;
  title: string;
  processStatus: "queued" | "running" | "succeeded" | "failed" | "needs_review";
  processReason: string;
  productId: string | null;
  processResult: { textDone?: boolean; images?: ProcessImagesResult | null };
  publishStatus: "not_requested" | "queued" | "running" | "succeeded" | "failed" | "needs_review";
  publishReason: string;
  publishResult: Record<string, unknown> & { resumeKind?: "images_pending" | "images_ready" };
  updatedAt: number;
}

export interface AutomationRunRecord {
  id: string;
  ownerOperatorId: string;
  accountId: string;
  shopId: string;
  status: "queued" | "running" | "needs_review" | "partial" | "completed";
  settings: Record<string, unknown>;
  createdAt: number;
  updatedAt: number;
  finishedAt: number | null;
  items: AutomationRunItemRecord[];
}

/** Per-product acknowledgement bound to the exact current warehouse revision. */
export interface AutomationPublishConfirmation {
  confirmedProductId: string;
  confirmedRevision: number;
}

export interface AutomationRunCreateRequest {
  accountId: string;
  shopId: string;
  settings: Record<string, unknown>;
  items: Array<{ key: string; detailId: string; shopId: string; title: string }>;
}

export interface ClaimRequest {
  targetShopId: string;
  accountId?: string | null;
  markCollected?: boolean;
}

export interface ClaimResult {
  claimed: boolean;
  detailId: string;
  fromShopId: string;
  targetShopId: string;
  mode: string;
  count: number;
  detailIds: string[];
  failures: Array<{ detailId?: string; reason?: string }>;
  collected: Record<string, { at: number; detailId: string }>;
}

/* ================================================================== *
 * 成品仓库（api.md §4）
 * ================================================================== */

export type ProductStatus = "ready" | "claimed" | "published" | "archived";
export type QualityReviewStatus = "verified" | "needs_review";
export type QualityReviewReason =
  | "missing_weight"
  | "missing_dimensions"
  | "default_dimensions"
  | "unverified"
  | "stale_review";

export interface Product {
  id: string;
  key: string;
  detailId: string;
  shopId: string;
  shopName: string;
  account: string;
  accountId: string;
  title: string;
  language: string | null;
  site: string;
  images: string[];
  image: string | null;
  /** 列表页专用缩略图（200px）。取不到时为空，卡片自动回退到 image。 */
  imageThumb?: string | null;
  imageCount: number;
  skuCount: number;
  /** 包裹重量 kg（后端从 payload.weight 带出，卡片右下角显示） */
  weight?: number | null;
  purchasePriceMin: string;
  purchasePriceMax: string;
  purchaseCurrency: string;
  cid: string | null;
  categoryName: string | null;
  categoryId: string | null;
  group: string | null;
  groupId: string | null;
  savedAt: number;
  claimed: boolean;
  claimedAt: number | null;
  claimedShopId: string | null;
  collected: Record<string, { at: number; detailId: string }>;
  qualityReview?: ProductQualityReview | null;
  qualityReviewStatus?: QualityReviewStatus;
  qualityReviewReasons?: QualityReviewReason[];
  /**
   * 产品标准判定「数据缺失、必须重新采集」（后端 product_standard 写入）。
   * 这类商品认领时会被静默跳过，卡片上要单独打标，否则看不出为什么一直没上架。
   */
  needsRecollect?: boolean;
  needsRecollectReason?: string;
  salesLast30: number;
  stock: number;
  status: ProductStatus | string;
  /** 学员成功发布过该商品的妙手店铺 ID。 */
  publishedShopIds?: string[];
  /**
   * 乐观并发版本号（每次写成功 +1）。
   * 老后端不返回这个字段 → 运行时是 undefined，前端按「不支持并发检查」处理，
   * 保存时不带 expectedRevision（老后端会忽略这个字段）。
   */
  revision?: number;
  /** 最后改动人的操作员名；空 / 缺省表示没记录（界面不显示「未知」占位） */
  updatedBy?: string | null;
  /**
   * 最后改动时间。列表接口老版本不回这个字段，详情一定有；
   * 没有时署名行只显示「谁改的」，不硬编一个时间出来。
   */
  updatedAt?: number;
}

export interface ProductQualityReview {
  weightKg: number;
  packageDimensions: {
    packageLength: number;
    packageWidth: number;
    packageHeight: number;
  };
  source: string;
  evidence: string;
  site: string;
  verifiedAt: number;
  verifiedByOperatorId: number;
  verifiedByOperatorName: string;
}

export interface ProductQualityReviewRequest {
  weightKg: number;
  packageLength: number;
  packageWidth: number;
  packageHeight: number;
  source: string;
  evidence: string;
  expectedRevision: number;
}

export interface CategoryFacet {
  name: string;
  cid: string;
  categoryId: string;
  count: number;
}

export interface GroupFacet {
  id: string;
  name: string;
  color: string;
  count: number;
}

export interface AccountFacet {
  accountId: string;
  name: string;
  count: number;
}

export interface WarehouseFacets {
  categories: CategoryFacet[];
  groups: GroupFacet[];
  accounts: AccountFacet[];
  /** 当前身份可见的全部商品数（与筛选条件无关，供「全部」chip 使用） */
  total?: number;
}

export interface WarehouseStats {
  totalProducts: number;
  totalClaimed: number;
  totalPublished: number;
  /**
   * 仓库容量上限（后端 `WAREHOUSE_MAX_ITEMS`，当前 2000）。
   *
   * 这几个字段是「提示」而不是「自动清理」：后端没有任何路径会自动删商品
   * （`trim_overflow` 默认拒绝执行），上限只用来在快满时提醒用户自己安排清理。
   * 可选是因为老后端不返回它们——前端不该因为后端版本旧就崩。
   */
  maxProducts?: number;
  /** 还能放多少件；到 0 说明满了，但**仍然能继续入仓**（只是会超过上限） */
  remaining?: number;
  /** 到 80% 提示线，界面据此显示提醒 */
  nearLimit?: boolean;
}

/** api.md §4.1 响应 */
export interface WarehouseResponse extends Page<Product> {
  facets?: WarehouseFacets;
  stats: WarehouseStats;
}

export type AutomationResultsResponse = Page<Product>;

export interface AutomationResultsImportResponse {
  added: number;
  ids: string[];
  /**
   * 未处理完（草稿未核验 / 图片没跑完）被跳过的商品 id（2026-12-01）。
   *
   * 以前这种情况会让整批 400 失败，用户不知道该去掉哪一件，
   * 只能一件件试。现在能入的先入，这里返回被跳过的，前端提示数量。
   */
  skipped?: string[];
  /**
   * 已经在成品仓库里的商品 id（2026-12-01）。
   *
   * 入库成功后 `automation_result` 会置成 False，原判定把它当成
   * 「未处理完成」→ 再点入库就整批 400「都还没处理完成」。
   * 现在单独回报，前端提示「已经在成品仓库里了」。
   */
  alreadyIn?: string[];
}

export type ProductSort = "savedDesc" | "savedAsc" | "priceAsc" | "priceDesc" | "titleAsc";

export interface WarehouseQuery {
  claimAccountId?: string | null;
  page?: number;
  pageSize?: number;
  categoryId?: string | null;
  cid?: string | null;
  groupId?: string | null;
  group?: string | null;
  q?: string | null;
  accountId?: string | null;
  status?: ProductStatus | null;
  qualityStatus?: QualityReviewStatus | null;
  /** 货源筛选：missing＝没有货源链接/已失效，present＝有。仅老师及以上 */
  sourceStatus?: "missing" | "present" | null;
  claimed?: boolean | null;
  sort?: ProductSort;
}

/** api.md §4.2 响应（product 较列表项多 payload / updatedAt） */
export interface ProductDetailProduct extends Product {
  payload: Record<string, unknown> | null;
  updatedAt: number;
}

export interface PublishHistoryEntry {
  logId: string;
  shopId: string;
  shopName: string;
  status: string;
  requestedAt: number;
  platformItemId: string | null;
}

export interface ProductImageJobBrief {
  id: string;
  source: ImageSource | string;
  status: ImageJobStatus | string;
  reservedMilliyuan: number;
  createdAt: number;
}

export interface ProductDetailResponse {
  product: ProductDetailProduct;
  publishHistory: PublishHistoryEntry[];
  imageJobs: ProductImageJobBrief[];
}

export interface ProductPatchRequest {
  categoryId?: string | null;
  cid?: string;
  name?: string;
  groupId?: string | null;
  title?: string;
  /**
   * 打开编辑器时看到的版本号。后端比对不一致就回 409 REVISION_CONFLICT，
   * 而不是把别人的改动盖掉。老后端忽略该字段，因此可以一直带。
   */
  expectedRevision?: number;
}

export interface ProductPatchResponse {
  product: Pick<
    Product,
    "id" | "key" | "title" | "cid" | "categoryId" | "categoryName" | "groupId" | "group"
  > & { updatedAt: number; revision?: number; updatedBy?: string | null };
}

export interface ProductDeleteResponse {
  deleted: boolean;
  id: string;
  filesRemoved: number;
  stats: Partial<WarehouseStats>;
}

export interface BatchCategoryRequest {
  ids: string[];
  categoryId?: string | null;
  cid?: string;
  name?: string;
  groupId?: string | null;
  /**
   * 批量改分类时对「每件商品各自当前版本」的期望值。
   * 后端逐件比对，任何一件对不上就整体回滚并回 409 REVISION_CONFLICT；
   * 老后端忽略该字段。
   */
  expectedRevisions?: Record<string, number>;
}

export interface BatchCategoryResponse {
  updated: number;
  requested: number;
  failed: Array<{ id: string; reason: string }>;
  products: Array<
    Pick<Product, "id" | "cid" | "categoryId" | "categoryName" | "groupId" | "group">
  >;
}

/* ================================================================== *
 * 自定义分组（api.md §5）
 * ================================================================== */

export type GroupColor = "slate" | "rose" | "amber" | "emerald" | "sky" | "violet";

export interface Group {
  id: string;
  name: string;
  color: GroupColor | string;
  sort: number;
  count: number;
  createdAt: number;
  updatedAt: number;
}

export interface GroupsResponse {
  groups: Group[];
  total: number;
}

export interface GroupCreateRequest {
  name: string;
  color?: GroupColor;
  sort?: number;
}

export interface GroupDeleteResponse {
  deleted: boolean;
  id: string;
  productsUnassigned: number;
}

/* ================================================================== *
 * 类目（api.md §6）
 * ================================================================== */

export interface CategoryNode {
  cid: string;
  parentCid: string | null;
  name: string;
  nameZh: string;
  path: string;
  depth: number;
  isLeaf: boolean;
  children: CategoryNode[];
}

export interface CategoryStats {
  total: number;
  leaf: number;
  cached: boolean;
}

export interface CategoryTreeResponse {
  site: string;
  rootCid: string | null;
  syncedAt: number;
  stale: boolean;
  tree: CategoryNode[];
  stats: CategoryStats;
}

/* ================================================================== *
 * 图片翻译（api.md §7）
 * ================================================================== */

export type ImageSource = "main" | "detail" | "sku";
export type ImageSize = "1:1" | "16:9" | "9:16";
export type ImageJobStatus = "queued" | "submitted" | "ready" | "unknown" | "failed";

export interface ImageTranslateItem {
  productId?: string | null;
  detailId?: string | null;
  source: ImageSource;
  url?: string;
  imageBase64?: string | null;
  size?: ImageSize | null;
  /** 人工核对结论：keep 跳过不译；不传按识别结果 */
  action?: "keep" | "translate" | null;
}

export interface ImageTranslateRequest {
  batchId?: string | null;
  size?: ImageSize;
  retryOcr?: boolean;
  items: ImageTranslateItem[];
}

export interface ImageBudget {
  limitMilliyuan: number;
  reservedMilliyuan: number;
  remainingMilliyuan: number;
  unitMilliyuan: number;
}

export interface ImageJobBrief {
  id: string;
  productId: string | null;
  source: ImageSource | string;
  status: ImageJobStatus | string;
  filename: string | null;
  publicUrl?: string | null;
  uploadedAt?: number | null;
  uploadError?: string;
  taskId?: string | null;
  reservedMilliyuan: number;
  reused: boolean;
}

export interface ImageTranslateResponse {
  batchId: string;
  accepted: number;
  reused: number;
  jobs: ImageJobBrief[];
  budget: ImageBudget;
  jobsUrl: string;
}

export interface ImageJob {
  id: string;
  batchId: string | null;
  productId: string | null;
  detailId: string | null;
  source: ImageSource | string;
  sourceUrl: string | null;
  status: ImageJobStatus | string;
  model: string | null;
  size: ImageSize | string | null;
  reservedMilliyuan: number;
  taskId: string | null;
  upstreamStatus: string | null;
  filename: string | null;
  previewUrl: string | null;
  publicUrl?: string | null;
  uploadedAt?: number | null;
  uploadError?: string;
  message: string | null;
  retryOf: string | null;
  attempt: number;
  createdAt: number;
  updatedAt: number;
  readyAt: number | null;
}

export interface ImageJobProgress {
  polledAt: number;
  elapsedSeconds: number;
  estimateSeconds: number;
}

export interface ImageJobResponse {
  job: ImageJob;
  progress: ImageJobProgress;
}

/**
 * GET /images/verify 的返回（密钥配置自检，不发起付费请求）。
 *
 * 老版有 verify_image_api.py 可以跑一次付费单图验证密钥，新版这条入口整个丢了，
 * 用户配错 image-key.txt 只能等批量翻译提交才发现。这个接口就是补回来的入口：
 * configured=false 时 message 里带着「文件放哪、叫什么名字」的具体说明。
 */
export interface ImageVerifyResponse {
  /** 是否已读到密钥（不代表密钥有效——有效性要走 POST 付费冒烟） */
  configured: boolean;
  /** direct=官方端点直连；proxy=走 AOHUANG_IMAGE_PROXY；未配置时为空串 */
  mode: "direct" | "proxy" | "";
  /** 只含前后各 4 位，如 "sk-a...4f9c"；绝不返回完整密钥 */
  keyHint: string;
  /** 人话来源，如「数据目录 image-key.txt」「老版遗留文件 codesonline-key.txt」 */
  source: string;
  /** 命中的文件绝对路径（环境变量来源时为空） */
  path: string;
  /** 实际会打的端点，便于核对代理地址有没有配错 */
  endpoint: string;
  /** 未配置时是可行动的处理说明；已配置时是「要不要做付费验证」的提示 */
  message: string;
}

/**
 * POST /images/verify 的返回（付费冒烟：真发一张 64×64 的图）。
 *
 * 注意：**失败也是 200**。后端把上游的失败翻进 body（ok=false + message 原文），
 * 只有「没带 confirm」（400）、「没配密钥」（503）、只读模式才会走 HTTP 错误。
 * 所以界面必须两种都看：先看 HTTP 错误，再看 ok 字段，否则一次失败会显示成成功。
 */
export interface ImageVerifyPaidResponse {
  /** 上游是否受理了这张测试图 */
  ok: boolean;
  /** 上游任务状态：submitted / ready / failed / unknown */
  status: string;
  /** 人话结论；失败时是上游错误原文（后端已抹掉密钥） */
  message: string;
  /** 这次冒烟占用的预算（毫元），成功失败都会占 */
  reservedMilliyuan: number;
  /** 与 GET 同源的密钥指纹（前后各 4 位） */
  keyHint: string;
  /** 实际打到的端点 */
  endpoint: string;
  /** 后端审计日志里的请求号，排查「谁在扣费」时用它对齐 */
  requestId: string;
  /** 上游任务 id（异步受理时才有） */
  taskId?: string;
}

/** GET /images/jobs 的返回（任务列表，带 publicUrl / uploadError） */
export interface ImageJobsResponse {
  items: ImageJob[];
  page: number;
  pageSize: number;
  total: number;
  hasMore: boolean;
  budget: ImageBudget;
}

/** POST /images/jobs/{id}/upload 的返回：传成功后 job.publicUrl 就有值了 */
export interface ImageJobUploadResponse {
  job: ImageJob;
}

/* ================================================================== *
 * 发布（api.md §8）
 * ================================================================== */

export type PublishItem =
  | { warehouseId: string; detailId?: undefined; shopId?: undefined }
  | { detailId: string; shopId: string; warehouseId?: undefined };

export interface PublishRequest {
  items: PublishItem[];
  shopId: string;
  accountId?: string | null;
  template?: string | null;
  exchangeRate?: string | null;
  language?: string | null;
  allowMismatch?: boolean;
  confirmUnverifiedSpecifications?: boolean;
  confirm: true;
  claimOnly?: boolean;
  titles?: Record<string, string>;
}

/**
 * 发布时按模板重算售价的明细（server/services/publish_service.py: _repricing 的 reports 项）。
 * 字段名与后端返回逐字对应：warehouseId / detailId / priceBefore / priceAfter /
 * currency / weightKg / changed / skuCount。后端在取不到样本价时会回 null。
 */
export interface RepricedEntry {
  warehouseId: string | null;
  detailId: string | null;
  priceBefore: string | null;
  priceAfter: string | null;
  currency: string;
  weightKg: string | null;
  /** 被改价的 SKU 数 */
  changed: number | null;
  /** 该商品的 SKU 总数 */
  skuCount: number | null;
}

export type PublishLogStatus = "processing" | "success" | "fail" | "cancel";

export interface PublishRecord {
  logId: string;
  detailId: string | null;
  shopId: string;
  shopName: string;
  status: PublishLogStatus | string;
  reason: string;
  requestedAt: number;
  platformItemId?: string | null;
}

export interface PublishResponse {
  publishRequested: boolean;
  mode: "direct" | "carrier" | string;
  batchId: string;
  targetShopId: string;
  published: string[];
  claimed: string[];
  failures: Array<{ detailId?: string; reason?: string }>;
  warning: string | null;
  repriced: RepricedEntry[];
  records: { total: number; items: PublishRecord[] };
}

export interface PublishLog {
  logId: string;
  detailId: string | null;
  warehouseId: string | null;
  warehouseKey: string | null;
  shopId: string;
  shopName: string;
  title: string;
  status: PublishLogStatus | string;
  reason: string;
  mode: string | null;
  batchId: string | null;
  scheduleId: string | null;
  accountId: string | null;
  platformItemId: string | null;
  itemEditUrl: string | null;
  attempts: number;
  requestedAt: number;
  finishedAt: number | null;
  /** 发起这次发布的操作员名；老后端 / 未记录时为 null */
  operatorName?: string | null;
}

export interface PublishLogsResponse extends Page<PublishLog> {
  benchOnly: boolean;
  platformTotal: number | null;
  degraded: boolean;
}

/* ================================================================== *
 * 定时发布（api.md §9）
 * ================================================================== */

export type ScheduleFrequency = "once" | "daily" | "weekly" | "monthly" | "range";
export type ScheduleRunStatus = "ok" | "submitted" | "partial" | "failed" | "empty";

export interface ScheduleLastResult {
  status: ScheduleRunStatus | string;
  count: number;
  submitted?: number;
  failed: number;
  at: number;
}

export interface Schedule {
  id: string;
  name: string;
  enabled: boolean;
  accountId: string;
  account: string;
  shopId: string;
  shopName: string;
  template: string;
  /**
   * 一次发多个店铺时的完整目标列表（每个店铺带自己站点的模板）。
   * 老任务返回空数组，界面上按「只有 shopId 那一个店铺」处理。
   */
  targets?: Array<{ shopId: string; template: string }>;
  frequency: ScheduleFrequency | string;
  days: number[];
  dayOfMonth: number[];
  startDate: string;
  endDate: string;
  time: string;
  perRun: number;
  selectedProductIds: string[];
  plannedRuns: number | null;
  completed: boolean;
  claimOnly: boolean;
  lastRunDate: string;
  attemptDate: string;
  attempts: number;
  nextDueAt: number | null;
  nextDueText: string;
  createdAt: number;
  updatedAt: number;
  lastResult?: ScheduleLastResult | null;
  /** 后端内存态：此刻正在执行（不落库，重启即消失）。 */
  running?: boolean;
}

export interface SchedulesResponse {
  items: Schedule[];
  total: number;
  serverTime: number;
}

export type ScheduleCreateRequest = Omit<
  Schedule,
  | "id"
  | "account"
  | "shopName"
  | "lastRunDate"
  | "attemptDate"
  | "attempts"
  | "nextDueAt"
  | "nextDueText"
  | "createdAt"
  | "completed"
  | "updatedAt"
  | "lastResult"
> & { name?: string | null; days?: number[]; dayOfMonth?: number[]; startDate?: string; endDate?: string };

export type SchedulePatchRequest = Partial<
  Omit<ScheduleCreateRequest, "accountId" | "shopId" | "template">
>;

export interface ScheduleDeleteResponse {
  deleted: boolean;
  id: string;
  logsKept: number;
}

export interface ScheduleRunResultItem {
  detailId: string | null;
  status: string;
  title?: string;
  reason?: string;
}

export interface ScheduleRunResult {
  taskId: string;
  status: ScheduleRunStatus | string;
  requested: number;
  count: number;
  submitted?: number;
  failed: number;
  reason: string;
  results: ScheduleRunResultItem[];
  at: number;
  runId?: string;
}

/* ================================================================== *
 * 违规词库（api.md §10）
 * ================================================================== */

export type WordCategory = "remove";
export type WordAction = "add" | "remove" | "import" | "remove-many" | "clear";
export type WordSource = "seed" | "manual";

export interface ViolationWord {
  id: string;
  word: string;
  normalized: string;
  action: WordCategory | string;
  source: WordSource | string;
  siteScope?: string | null;
  sourceUrl?: string | null;
  ruleVersion?: string | null;
  enabled: boolean;
  createdAt: number;
}

export interface WordCounts {
  remove: number;
  review: number;
  limit: number;
  remaining: number;
}

export interface ViolationWordsResponse extends Page<ViolationWord> {
  counts: WordCounts;
}

export interface WordsMutationRequest {
  action: WordAction;
  word?: string;
  /** 数组或纯文本都接受，纯文本按换行/逗号/顿号/分号/制表符切分 */
  words?: string[] | string;
  category?: WordCategory;
  siteScope?: string | null;
  sourceUrl?: string | null;
  ruleVersion?: string | null;
  mode?: "append" | "replace";
  confirm?: true;
}

export interface WordsMutationResponse {
  items: ViolationWord[];
  added: number;
  removed: number;
  /** 被跳过的**词**本身（重复、超长、放不下），不只是个数 */
  skipped: string[];
  skippedCount: number;
  /** 超过单次 500 条上限时截断，剩余部分需要再提交一次 */
  truncated?: boolean;
  processed?: number;
  limit?: number;
  counts: WordCounts;
}

/* ================================================================== *
 * 批次编排（POST /batch 系列）
 *
 * 后端没有常驻线程：`POST /batch/{id}/step` 只推进一件，调用方（界面上的
 * 「推进一步」/ 自动推进开关）自己循环。字段名全部按
 * services/batch_service.py 的 serialize() / serialize_item() 抄，
 * 不是按老版 automation-batch.json 的形状猜的。
 * ================================================================== */

/** 批次状态机：pending → running → done，可 paused / stopped / failed */
export type BatchStatus =
  | "pending"
  | "running"
  | "paused"
  | "stopped"
  | "done"
  | "failed";

/** 子项状态：running 表示「正在提交」，崩在这个状态上即结果未知 */
export type BatchItemStatus = "pending" | "running" | "ok" | "failed" | "skipped";

/** batch.results 里的结果快照（人工核对看的就是这份） */
export interface BatchResultRow {
  detailId: string;
  status: BatchItemStatus | string;
  message: string;
  attempt: number;
  at: number;
  /** 发布任务才有：这条结果属于哪个店铺（detailId 里也带着，这里方便直接取） */
  shopId?: string;
}

/**
 * batch.errors 里的一条。
 *
 * 老后端只存「纯字符串」或 `{detailId, message, attempt, at, unknownResult}`；
 * 2026-12-08 起后端写结构化记录（kind=permanent/failure/interrupted），
 * 目的是让**账号级**错误（例如没授权「阿里1688」采集源）直接显示在卡片上，
 * 不必点「查看明细」。两种形状并存，所以除了 message 全部可选，
 * 渲染时用 `batchErrorText()` 统一取文案。
 */
export interface BatchErrorRow {
  /** permanent = 账号/授权类（去妙手后台修）；failure = 逐件失败；interrupted = 任务中断 */
  kind?: "permanent" | "failure" | "interrupted" | string;
  code?: string;
  message: string;
  /** 该做什么，直接上屏 */
  action?: string;
  /** true = 必须重新授权/绑定采集源，重试无用 */
  needAuth?: boolean;
  /** 缺授权的采集渠道（阿里1688 / 淘宝 …） */
  channel?: string;
  /** 上游原文，排查用，不直接给人看 */
  upstream?: string;
  failedCount?: number;
  at: number;
  /** 老字段：老后端逐件失败记录 */
  detailId?: string;
  attempt?: number;
  /** true = 上一次提交结果未知，重跑前必须先去妙手核对 */
  unknownResult?: boolean;
}

/** 逐件处理参数，键名与 /collect-box/{id}/process 的 ProcessRequest 对齐 */
export interface BatchSettings {
  language?: string;
  template?: string;
  groupId?: string | null;
  exchangeRate?: string | number | null;
  /** false = 只预览不入仓 */
  save?: boolean;
  processImages?: boolean;
  mainImageCount?: number;
  /**
   * 批次种类。`warehouse_claim` = 认领到采集箱，`publish_job` = 发布到店铺。
   * 两种任务共用同一张批次表和同一个面板，前端靠这个字段决定说哪套话。
   */
  kind?: "warehouse_claim" | "publish_job" | string;
  /** 发布任务的目标店铺（每店带自己站点的模板名） */
  targets?: Array<{ shopId: string; template: string }>;
  /** 发布任务的仓库商品 id 清单 */
  warehouseIds?: string[];
  /**
   * 重试时只跑这些「店铺 × 商品」，跑完即清。
   * 有它说明这一轮是单店重试，不是整批首发。
   */
  runPlan?: Array<{ shopId: string; template: string; warehouseIds: string[] }>;
  /** 认领任务当前组的准备与校验进度；最终成功数以 Batch.results 为准。 */
  progress?: {
    stage: string;
    offset?: number;
    total?: number;
    groupSize?: number;
    processed?: number;
    verified?: number;
    saved?: number;
    failed?: number;
    warehouseId?: string;
    /** 认领：已建出的空草稿数（复制阶段唯一有意义的进度，别处不用） */
    created?: number;
    /**
     * 认领：本组开始时间（秒级 epoch），与 `processed` 同源，用来算速度。
     *
     * 2026-12-01 从 `startedAt` 改名：它每组重置，而 `offset` 是跨组累计的，
     * 两个量相除没有意义（第二组 30 件时拿「本组 60 秒」除以「累计 130 件」
     * 会算出个位数秒/件）。
     */
    groupStartedAt?: number;
    detailId?: string;
    /**
     * 采集阶段的存活信号（2026-12-01 加）。
     *
     * 当天两个批次卡在 `stage=copying`、`created=0` 十几分钟，界面上只有
     * 一句「正在批量复制采集箱载体」，分不清是慢还是死了。这几个字段让
     * 界面能显示「第 3 次尝试、已建出 0 / 100、已用 4 分钟」。
     */
    built?: number;
    need?: number;
    attempt?: number;
    rounds?: number;
    elapsed?: number;
    /** 发布任务：当前发到第几个店铺 / 共几个店铺 */
    shopIndex?: number;
    shopTotal?: number;
    /** 发布任务：本轮真正要发的件数（重试时是子集） */
    attempted?: number;
    /** 发布任务：本轮已成功 / 已失败的件数 */
    succeeded?: number;
    /**
     * 永久错误信号（2026-12-08）。
     *
     * `stage=blocked` + `permanent=true` 表示整批停下等人处理：妙手账号没授权
     * 采集源（如「阿里1688」）时，`fetch_items` 每条链接都会失败，继续跑只是
     * 空转。`reason` / `action` 是给人看的结论与动作，`channel` 是缺授权的渠道。
     */
    permanent?: boolean;
    needAuth?: boolean;
    reason?: string;
    action?: string;
    channel?: string;
    /** 那条失败链接（排查用） */
    link?: string;
    /** 逐件失败的一行原因（`link_failed` / `copy_deferred` 等） */
    error?: string;
  };
}

export interface Batch {
  id: string;
  status: BatchStatus | string;
  accountId: string | null;
  /** 妙手账号名（吴丽玲 / 梁静 …）。老后端没有这个字段，前端退回只显示店铺。 */
  accountName?: string;
  shopId: string;
  /** 店铺名列表，与 shopId 的逗号分项一一对应。查不到时后端退回原始数字。 */
  shopNames?: string[];
  /** 店铺对应的国家/站点名（`{shopId: "马来西亚"}`），2026-12-26 加。 */
  shopSiteNames?: Record<string, string>;
  detailIds: string[];
  /** 指向 detailIds 里的下一条；失败不推进 */
  currentIndex: number;
  settings: BatchSettings;
  results: BatchResultRow[];
  errors: BatchErrorRow[];
  createdAt: number;
  updatedAt: number;
  finishedAt: number | null;
  /** 还剩几件没处理（待跑 + 失败待重试），后端算好，前端不用自己数 */
  remaining: number;
  /** 创建这个批次的操作员名；老后端 / 未记录时为 null */
  operatorName?: string | null;
}

export interface BatchItem {
  id: string;
  batchId: string;
  detailId: string;
  status: BatchItemStatus | string;
  /** 失败原因 / 跳过原因，直接给人看 */
  message: string;
  /** 详情快照 sha256，幂等闸的判据 */
  payloadHash: string;
  attempt: number;
  createdAt: number;
  updatedAt: number;
}

/** GET /batch —— {items, total}（limit 由后端夹到 1..200） */
export interface BatchListResponse {
  items: Batch[];
  total: number;
}

/** GET /batch/{id}、POST /batch —— {batch, items} */
export interface BatchDetailResponse {
  batch: Batch;
  items: BatchItem[];
}

export interface BatchCreateRequest {
  detailIds: string[];
  shopId: string;
  accountId?: string | null;
  /** 逐件参数；老版散在 body 顶层的 template / language 等，新版统一进 settings */
  settings?: BatchSettings;
}

/** POST /batch/{id}/step —— 一件的结果 */
export interface BatchStepResponse {
  batch: Batch;
  item: BatchItem | null;
  /** true = 这一件推进成功；false 可能是暂停中，也可能是这件失败了 */
  advanced: boolean;
  /** 后端给的人话原因，前端直接展示，不自己编 */
  message: string;
  product?: Record<string, unknown>;
  images?: Record<string, unknown>;
}

/** POST /batch/{id}/control —— 暂停 / 继续 / 停止 */
export type BatchControlAction = "pause" | "resume" | "stop";

export interface BatchControlResponse {
  batch: Batch;
  message: string;
}

/** POST /batch/{id}/retry-failed */
export interface BatchRetryResponse {
  batch: Batch;
  retried: number;
  message: string;
}

/**
 * POST /publish-jobs/{id}/retry —— 只重跑失败的店铺 / 失败的商品。
 *
 * 发布不可撤销，所以后端按 BatchItem 的逐件状态挑 failed / pending 重跑，
 * 已经发成功的一件都不碰。`shops` 是这次会重试的店铺 id。
 */
export interface PublishJobRetryResponse {
  batch: Batch;
  items: BatchItem[];
  /** 这次要重试的件数（店铺 × 商品） */
  retried: number;
  /** 这次要重试的店铺 id */
  shops: string[];
  message: string;
}

/** DELETE /batch/{id} */
export interface BatchDeleteResult {
  deleted: boolean;
  id: string;
  items: number;
}

/* ================================================================== *
 * 系统（api.md §11）
 * ================================================================== */

export interface SystemVersion {
  name: string;
  nameEn?: string;
  current: string;
  latest: string;
  updateAvailable: boolean;
  ok: boolean;
  error?: string;
  url?: string;
  sha256?: string;
  sizeBytes?: number;
  /**
   * 增量包清单（2026-12-04）：只含 app.asar + web，约 0.3MB。
   *
   * 存在且 `runtime` 与本机 Electron 版本一致时，客户端只下这一小包，
   * 不再重下 71MB 整包。判定在主进程（`planUpdate`），渲染层只负责透传。
   */
  payload?: {
    url?: string;
    sha256?: string;
    sizeBytes?: number;
    runtime?: string;
  } | null;
  notes?: string;
  publishedAt?: string;
  channel?: string;
  manifestUrl: string;
  platform?: string;
  checkedAt: number;
  /**
   * 以下字段只有 GET /system/update 会回（/system/version 没有）：
   * 光知道「有新版本」不够，界面还得知道能不能装、是不是只读，
   * 否则用户点了下载才被 403 或 UNSUPPORTED_PLATFORM 拦住。
   */
  /** 上次下载留下的安装包，可直接安装；空串 / null 表示没有 */
  pendingFile?: string | null;
  /** GET 恒为 false（只查询不落盘），POST 下载成功后才为 true */
  downloaded?: boolean;
  /** 当前平台能否自动（静默）安装 */
  canInstall?: boolean;
  /** 只读模式：服务端会拒绝下载，按钮要提前禁掉 */
  readOnly?: boolean;
  /** 上游给了 sha256 且对上才算校验通过；false = 这份包来源未被证明 */
  sha256Verified?: boolean;
  /** 安装包落盘路径（POST 返回） */
  path?: string;
  /** 实际写入字节数（POST 返回；与清单里的 sizeBytes 不是一回事） */
  size?: number;
}

export interface SystemUpdateRequest {
  url: string;
  sha256: string;
  restart?: boolean;
}

/** POST /system/update 请求体：url / sha256 都可以不传，不传就用清单里的 */
export interface UpdateDownloadRequest {
  url?: string;
  sha256?: string;
  /** true = 下完立刻静默安装（会退出当前程序） */
  install?: boolean;
}

/**
 * POST /system/update 的返回。
 *
 * 字段多给 `?`：共享模式下服务端只回 `accepted:false / downloaded:false`，
 * 没有 path / size，界面按「没下成」处理即可，不该被类型骗成一定有值。
 */
export interface UpdateDownloadResult {
  ok?: boolean;
  accepted?: boolean;
  version?: string;
  url?: string;
  /** 落盘路径（`file` 是后端同值老字段，两个都留着防其中一边改名） */
  path?: string;
  file?: string;
  /** 实际写入字节数 */
  size?: number;
  /** 本地算出来的摘要，未必等于清单里的 */
  sha256?: string;
  /** 只有上游给了 sha256 并且校验通过才是 true */
  sha256Verified?: boolean;
  downloaded?: boolean;
  canInstall?: boolean;
  /** install: true 时后端拉起安装器的结果（平台相关，前端只透传不解释） */
  installed?: unknown;
  willRestart?: boolean;
  /** 未下载的原因（如 shared-mode） */
  reason?: string;
}

export interface SystemUpdateResponse {
  ok: boolean;
  accepted: boolean;
  reason?: string;
  version?: string;
  file?: string;
  sha256?: string;
  sizeBytes?: number;
  willRestart?: boolean;
  startedAt?: number;
}

export interface HealthResponse {
  ok: boolean;
  name: string;
  version: string;
  db: "ok" | "migrating" | "error";
  uptimeSeconds: number;
}

/* ================================================================== *
 * 操作员与审计日志（多用户协作）
 *
 * 契约要点：
 *   · token 只在 POST /operators 与 POST /operators/{id}/rotate 的响应里出现一次，
 *     后端只存哈希，之后再也拿不回来 —— 界面必须当场把明文摊开让人复制。
 *   · 请求带 X-Operator（或 Authorization: Bearer）认人；都不带则归到内置「本机」。
 *   · 本机密钥（secret.key）解析出来的是内置的「本机」操作员，不是某个真人。
 * ================================================================== */

export interface Operator {
  id: string;
  name: string;
  /** 6 位随机字母数字 ID，便于快速找人 */
  shortId?: string;
  username?: string | null;
  /** 已绑定邮箱的脱敏显示；完整地址只在用户输入时短暂存在前端表单。 */
  email?: string | null;
  hasEmail?: boolean;
  emailVerified?: boolean;
  hasLoginCredentials?: boolean;
  /** 管理员能改名 / 停用 / 重置别人的 token */
  admin: boolean;
  /** 三级角色：admin / teacher / member */
  role?: "admin" | "teacher" | "member";
  /** 停用后该 token 立即失效，但历史记录保留 */
  enabled: boolean;
  /** 最后一次带该 token 发起请求的时间（Unix 秒）；从未用过为 null */
  lastActiveAt: number | null;
  createdAt: number;
  /** 只有最高权限账号可以授予或撤销老师身份 */
  canManageRoles?: boolean;
  /** 内置「本机」操作员：不可改名、不可停用、不可重置 */
  builtin?: boolean;
  /** 老师可见的学员妙手账号绑定摘要，不包含密钥明文。 */
  miaoshouBinding?: MiaoshouBindingSummary | null;
  /** 老师可见的全部学员妙手账号绑定摘要。 */
  miaoshouBindings?: MiaoshouBindingSummary[];
}

export interface MiaoshouBindingSummary {
  linked: boolean;
  appIdHint: string | null;
  secretHint: string | null;
  status: string;
  boundAt: number | null;
}

export interface SoftwareLoginResponse {
  operator: Pick<Operator, "id" | "name" | "role">;
  token: string;
  mustChangePassword: boolean;
}

export interface SoftwareRegisterRequest {
  name: string;
  email: string;
  password: string;
  code: string;
}

export interface EmailCodeRequest {
  email: string;
}

export interface EmailCodeConfirmRequest {
  email: string;
  code: string;
}

export interface EmailCodeResponse {
  ok: true;
}

export interface EmailVerificationResponse extends EmailCodeResponse {
  email: string;
  emailVerified: true;
}

export interface StudentCreateRequest {
  name: string;
  username: string;
  password: string;
}

export interface StudentCreateResponse {
  operator: Operator & { username?: string };
}

export interface OperatorsResponse {
  operators: Operator[];
  total: number;
  /** 当前请求所用的身份（无 X-Operator 时为内置「本机」） */
  current?: Operator | null;
}

export interface OperatorCreateRequest {
  name: string;
  admin?: boolean;
  role?: "admin" | "teacher" | "member";
}

/** POST /operators、POST /operators/{id}/rotate 的响应 —— token 只在这里出现一次 */
export interface OperatorTokenResponse {
  operator: Operator;
  token: string;
}

export interface OperatorPatchRequest {
  name?: string;
  role?: "admin" | "teacher" | "member";
}

/** GET /audit-logs 的查询参数 */
export interface AuditLogQuery {
  operatorId?: string | null;
  /** 动作标识，如 warehouse.patch、publish.submit */
  action?: string | null;
  targetKind?: string | null;
  /** 结果：success / failed / blocked */
  result?: string | null;
  limit?: number;
  /** 游标：返回该时间点之前的记录（Unix 秒） */
  before?: number | null;
}

export type AuditLogResult = "success" | "failed" | "blocked" | string;

export interface AuditLog {
  id: string;
  operatorId: string | null;
  operatorName: string;
  /** 动作标识（英文点号命名，界面按 ACTION_TEXT 翻译） */
  action: string;
  /** 对象类型：product / batch / publish / schedule / operator … */
  targetKind: string | null;
  targetId: string | null;
  /** 给人看的一句话：对象是什么 */
  targetLabel: string | null;
  result: AuditLogResult;
  /** 失败/拦截的原因；成功时为空串 */
  message: string | null;
  /** 结构化附加信息（版本号、数量等） */
  details: Record<string, unknown> | null;
  createdAt: number;
}

/** GET /audit-logs 的响应：游标分页（不是 page/pageSize） */
export interface AuditLogsResponse {
  items: AuditLog[];
  total: number;
  /** 下一页游标；为 null 表示到底了 */
  nextBefore: number | null;
}
