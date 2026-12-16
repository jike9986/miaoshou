import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import {
  ArrowLeft,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  ChevronUp,
  Images,
  Languages,
  Ruler,
  Save,
  Tag,
  Wallet,
  X,
} from "lucide-react";
import {
  Badge,
  Button,
  Card,
  EmptyState,
  Field,
  InlineError,
  Input,
  SkeletonCardGrid,
  toast,
} from "@/components/ui";
import { PageContent, PageHeader } from "@/components/layout/PageHeader";

import { RemoteImage } from "@/features/shared/RemoteImage";
import { CategoryPicker, type PickerNode } from "@/features/warehouse/CategoryPicker";
import { useBatchCategory, useCategoryTree, useProductDetail, usePatchProduct, usePatchProductImages, useTranslateProductColors, useReviewProductQuality } from "@/lib/queries";
import { copyImageToClipboard } from "@/lib/clipboard";
import { SourceLinkCard } from "./SourceLinkCard";
import { apiErrorMessage } from "@/lib/api";
import { useOperatorIdentity } from "@/lib/operator";
import { formatCount, formatPrice, thumbImageUrl } from "@/lib/utils";
import { cn } from "@/lib/utils";

/**
 * 商品详情**页面**（不是侧边抽屉）。
 *
 * 为什么改页面：抽屉里塞十几节内容，一屏放不下，看规格和价格要反复滚；
 * 而且抽屉会盖住列表，对照多件商品时非常别扭。改成独立页面后地址栏有
 * `/warehouse/:id`，可以直接分享、刷新、前进后退。
 *
 * 排版顺序按负责人 2026-11-07 的要求固定：
 *   ① 标题 ② 详情图（横向滑动，点开大图可翻页）
 *   ③ 类目（单独一行，内嵌三栏联动选择器，不弹窗）
 *   ④ SKU 颜色与尺码（颜色用大图卡片）⑤ 价格（框内滚动，列宽均分）
 *   ⑥ 尺码图（按原始比例显示）⑦ 重量与尺寸（老师在卡内直接改）
 *
 * 权限：学员只读（看得到全部内容，没有编辑控件）；
 *      老师/管理员可以改标题、类目、SKU、价格、尺码图、重量尺寸。
 */

function SectionTitle({ children }: { children: React.ReactNode }) {
  return (
    <h2 className="text-[13px] font-semibold tracking-tight text-fg">{children}</h2>
  );
}

/** 从 payload 里取详情图 URL，去重保序。 */
function detailImageUrls(payload: Record<string, unknown> | null | undefined): string[] {
  const notes = String(payload?.notes ?? "");
  if (!notes) return [];
  const matches = notes.match(/https?:\/\/[^\s"'<>\\]+/gi)
    ?.map(url => url.replace(/[),;\]]+$/, ""))
    ?? [];
  return [...new Set(matches)];
}

/** SKU 按维度分组：颜色一组、尺码一组，保持原始顺序。 */
interface SkuDimension {
  name: string;
  values: Array<{ label: string; imageUrl?: string }>;
}

function skuDimensions(payload: Record<string, unknown> | null | undefined): SkuDimension[] {
  const props = payload?.skuPropertyList;
  if (!Array.isArray(props)) return [];
  return props
    .map((prop) => {
      const record = (prop ?? {}) as Record<string, unknown>;
      const name = String(record.attrName ?? record.propName ?? "").trim();
      const values = Array.isArray(record.attrValueList) ? record.attrValueList : [];
      return {
        name: name || "规格",
        values: values
          .map((value) => {
            const item = (value ?? {}) as Record<string, unknown>;
            const label = String(item.attrValue ?? "").trim();
            if (!label) return null;
            const imageUrl = String(
              item.imgUrl ?? item.imageUrl ?? (Array.isArray(item.imgUrls) ? item.imgUrls[0] : "") ?? ""
            );
            return imageUrl ? { label, imageUrl } : { label };
          })
          .filter((item): item is { label: string; imageUrl?: string } => item !== null),
      };
    })
    .filter((dimension) => dimension.values.length > 0);
}

/** 各 SKU 的价格与库存（用于第 ⑤ 节）。 */
interface SkuPriceRow {
  dims: string[];
  skuCode: string;
  purchasePrice: string;
  stock: string;
}

interface SkuPriceData {
  dimNames: string[];
  rows: SkuPriceRow[];
}

const DIM_NAME_ZH: Record<string, string> = {
  color: "颜色", colour: "颜色", warna: "颜色",
  size: "尺码", ukuran: "尺码",
};
function dimLabel(name: string): string {
  return DIM_NAME_ZH[name.trim().toLowerCase()] ?? name;
}

function skuPrices(payload: Record<string, unknown> | null | undefined): SkuPriceData {
  const map = payload?.skuMap;
  if (!map || typeof map !== "object") return { dimNames: [], rows: [] };
  const props = Array.isArray(payload?.skuPropertyList)
    ? (payload!.skuPropertyList as Record<string, unknown>[])
    : [];
  const dimNames: string[] = [];
  // 全局 id→label 映射
  const flatIdToLabel = new Map<string, string>();
  // id→所属维度下标：用于把 key 的每段放进正确的列
  const idToDimIndex = new Map<string, number>();
  for (const [dimIdx, prop] of props.entries()) {
    const record = (prop ?? {}) as Record<string, unknown>;
    const name = String(record.attrName ?? record.propName ?? "").trim();
    const values = Array.isArray(record.attrValueList) ? record.attrValueList : [];
    for (const value of values) {
      const item = (value ?? {}) as Record<string, unknown>;
      const id = String(item.attrValueId ?? "").trim();
      const label = String(item.attrValue ?? "").trim();
      if (id && label) {
        flatIdToLabel.set(id, label);
        idToDimIndex.set(id, dimIdx);
      }
    }
    dimNames.push(dimLabel(name || "规格"));
  }
  const rows: SkuPriceRow[] = [];
  for (const [key, value] of Object.entries(map as Record<string, unknown>)) {
    const sku = (value ?? {}) as Record<string, unknown>;
    if (String(sku.isDelete ?? "0") === "1") continue;
    const parts = String(key).split(";").map((p) => p.trim()).filter(Boolean);
    // 按维度顺序分槽：每段 ID 查所属维度下标，放进对应槽位
    const dims = new Array<string>(Math.max(dimNames.length, 1)).fill("—");
    for (const part of parts) {
      const idx = idToDimIndex.get(part);
      if (idx !== undefined && idx < dims.length) {
        dims[idx] = flatIdToLabel.get(part) ?? part;
      } else if (idx === undefined) {
        // 找不到归属时，放到第一个还是"—"的槽
        const slot = dims.findIndex((d) => d === "—");
        if (slot >= 0) dims[slot] = flatIdToLabel.get(part) ?? part;
      }
    }
    rows.push({
      dims: dims.slice(0, Math.max(dimNames.length, 1)),
      skuCode: String(sku.outSkuId ?? sku.skuId ?? sku.skuCode ?? ""),
      purchasePrice: String(sku.originPrice ?? ""),
      stock: String(sku.stock ?? sku.quantity ?? "0"),
    });
  }
  return { dimNames, rows };
}

export function ProductDetailPage() {
  const { ident } = useParams<{ ident: string }>();
  const navigate = useNavigate();
  // 返回上一页而不是硬跳 /warehouse（负责人口径 2026-11-12：
  // 「我在成品仓库自动化处理的点击详情打开然后返回就自动到商品列表了」）。
  //
  // 详情页可以从商品列表、自动化结果、批次三个 tab 点开，硬跳 /warehouse
  // 会丢掉来源 tab 与筛选条件，用户每次都要重新点回去。
  // 优先 history.back()，只有在没有历史记录（直接打开详情链接）时才回列表。
  const goBack = () => {
    if (window.history.length > 1) {
      navigate(-1);
      return;
    }
    navigate("/warehouse");
  };
  const identity = useOperatorIdentity();
  const isMember = identity?.role === "member";

  // includePayload=true：详情页要展示详情图、SKU 规格、价格、尺码图，
  // 这些都在 payload 里（列表接口不带 payload，体积太大）。
  const detail = useProductDetail(ident ?? null, true);
  const update = usePatchProduct();
  const patchImages = usePatchProductImages();
  const reviewQuality = useReviewProductQuality();
  const batchCategory = useBatchCategory();
  // 类目三栏选择器需要的树。带 accountId —— 类目缓存按妙手账号隔离存，
  // 不传就只能命中全局哨兵，树会是空的。
  const categoryTree = useCategoryTree(
    { accountId: detail.data?.product?.accountId ?? null, depth: 6, leafOnly: false },
    Boolean(detail.data?.product?.accountId),
  );

  const product = detail.data?.product;
  const payload = (product?.payload ?? null) as Record<string, unknown> | null;

  const deleteDetailImage = useCallback((urlToDelete: string) => {
    if (!product?.id || !payload) return;
    const notes = String(payload.notes ?? "");
    const escaped = urlToDelete.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    const newNotes = notes
      .replace(new RegExp(`<img[^>]*src=["']?${escaped}["']?[^>]*/?>`, "gi"), "")
      .replace(/<p[^>]*>\s*<\/p>/g, "")
      .trim();
    patchImages.mutate(
      { id: String(product.id), patch: { notes: newNotes, confirm: true, expectedRevision: product.revision } },
      {
        onSuccess: () => { toast.success("已删除详情图"); void detail.refetch(); },
        onError: (error) => toast.error("删除失败", { description: apiErrorMessage(error) }),
      }
    );
  }, [product, payload, patchImages, detail]);

  /** 删除一个规格值（颜色 / 尺码）。2026-12-05，负责人要求。
   *
   * 为什么需要：妙手侧一个商品自带 8 个颜色 SKU，程序只翻译不增删，
   * 而本页原来只读展示 —— 多出来的颜色（Hijau Zaitun / Unta）没有任何入口删。
   *
   * 改的是 `payload.skuPropertyList` 里对应维度的 `attrValueList`：
   * 按 `attrValue`（显示文本）匹配整项移除，其余维度原样保留。
   *
   * 走 PATCH /warehouse/{id}/images（`skuPropertyList` 字段），只改本地、
   * 不推上游。**注意**：重新从妙手拉详情会带回原值 —— 要彻底去掉
   * 必须同时去妙手后台删该 SKU。这一点在确认框里写明，不能让用户误以为
   * 删了就永久没了。
   */
  const removeSkuValue = useCallback((dimName: string, label: string) => {
    if (!product?.id || !payload) return;
    const props = Array.isArray(payload.skuPropertyList)
      ? (payload.skuPropertyList as Array<Record<string, unknown>>)
      : [];
    if (!props.length) return;
    let removed = false;
    const next = props.map((prop) => {
      const name = String(prop.attrName ?? prop.propName ?? "").trim() || "规格";
      if (name !== dimName) return prop;
      const list = Array.isArray(prop.attrValueList) ? prop.attrValueList : [];
      const kept = list.filter((value) => {
        const item = (value ?? {}) as Record<string, unknown>;
        const text = String(item.attrValue ?? "").trim();
        if (text === label) {
          removed = true;
          return false;
        }
        return true;
      });
      return { ...prop, attrValueList: kept };
    });
    if (!removed) return;
    if (!window.confirm(
      `删除规格值「${label}」？\n\n` +
      `只改本系统里的显示，不会同步到妙手后台。\n` +
      `如果之后重新从妙手拉取详情，这个值会再回来 —— ` +
      `要彻底去掉请同时去妙手后台删除该 SKU。`
    )) return;
    patchImages.mutate(
      {
        id: String(product.id),
        patch: {
          skuPropertyList: next,
          confirm: true,
          expectedRevision: product.revision,
        },
      },
      {
        onSuccess: () => {
          toast.success(`已删除规格值「${label}」`);
          void detail.refetch();
        },
        onError: (error) =>
          toast.error("删除失败", { description: apiErrorMessage(error) }),
      }
    );
  }, [product, payload, patchImages, detail]);

  // 当前类目的中文路径（product.categoryName 是叶子名，看不出层级）
  const categoryLabel = useMemo(() => {
    const cid = product?.cid;
    if (!cid) return "";
    const roots = (categoryTree.data?.tree ?? []) as PickerNode[];
    const walk = (nodes: PickerNode[], trail: string[]): string | null => {
      for (const node of nodes) {
        const next = [...trail, node.nameZh || node.name || node.cid];
        if (node.cid === cid) return next.join(" / ");
        const hit = walk(node.children ?? [], next);
        if (hit) return hit;
      }
      return null;
    };
    return walk(roots, []) ?? "";
  }, [categoryTree.data?.tree, product?.cid]);

  const [title, setTitle] = useState("");
  const [titleDirty, setTitleDirty] = useState(false);
  const [lightbox, setLightbox] = useState<number | null>(null);
  // 类目选择器默认收起，点当前类目才展开（与妙手一致）
  const [categoryOpen, setCategoryOpen] = useState(false);
  const [weight, setWeight] = useState("");
  const [length, setLength] = useState("");
  const [width, setWidth] = useState("");
  const [height, setHeight] = useState("");
  // 核验来源/依据不再让用户填（界面已去掉这两个输入框），保存时自动带上；
  // 用户若在别处填过就沿用，没填就用默认文案。
  const [qualitySource] = useState("");
  const [qualityEvidence] = useState("");
  const [qualityError, setQualityError] = useState<string | null>(null);

  useEffect(() => {
    if (!product) return;
    setTitle(product.title ?? "");
    setTitleDirty(false);
    // 依赖故意只写 product.id：同一件商品保存后 refetch 会把 product 换成
    // 新对象，如果依赖整个 product，用户正在编辑的标题会被冲掉。
    // 只在切换到另一件商品时才重置。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [product?.id]);

  useEffect(() => {
    if (!payload) return;
    setWeight(String(payload.weight ?? ""));
    setLength(String(payload.packageLength ?? ""));
    setWidth(String(payload.packageWidth ?? ""));
    setHeight(String(payload.packageHeight ?? ""));
  }, [product?.id, payload]);

  const images = useMemo(() => detailImageUrls(payload), [payload]);
  const dimensions = useMemo(() => skuDimensions(payload), [payload]);
  const priceData = useMemo(() => skuPrices(payload), [payload]);

  const mainImage = product?.image ?? "";
  const allImages = useMemo(
    () => (mainImage ? [mainImage, ...images.filter((url) => url !== mainImage)] : images),
    [mainImage, images]
  );

  // 大图查看器用「主图 + 详情图 + 颜色规格图 + 尺码图」的合集。
  // 尺码图、颜色规格图原先不在 allImages 里，点它们只能 window.open 兜底 ——
  // 而主进程的 setWindowOpenHandler 会把非可信地址交给 shell.openExternal，
  // 于是图片跑到浏览器里打开了。放进合集后点它就走应用内查看器。
  const sizeChartUrl = String(payload?.sizeChart ?? "");
  const skuImageUrls = useMemo(() => {
    const urls: string[] = [];
    for (const dim of dimensions) {
      for (const val of dim.values) {
        if (val.imageUrl && !urls.includes(val.imageUrl)) urls.push(val.imageUrl);
      }
    }
    return urls;
  }, [dimensions]);
  const viewerImages = useMemo(() => {
    const extra = [...skuImageUrls, sizeChartUrl].filter((u) => u && !allImages.includes(u));
    return extra.length > 0 ? [...allImages, ...extra] : allImages;
  }, [allImages, skuImageUrls, sizeChartUrl]);
  // 查看器当前显示的是哪一张；开尺码图时用它定位
  const openInViewer = (url: string): void => {
    const index = viewerImages.indexOf(url);
    if (index >= 0) setLightbox(index);
  };

  const saveTitle = (): void => {
    if (!product) return;
    update.mutate(
      { id: String(product.id), patch: { title } },
      {
        onSuccess: () => {
          setTitleDirty(false);
          toast.success("标题已保存");
          void detail.refetch();
        },
        onError: (error) => toast.error("保存标题失败", { description: apiErrorMessage(error) }),
      }
    );
  };

  /** 上次已保存的尺寸快照，用来避免重复提交（'' = 强制下次一定提交） */
  const savedDimsRef = useRef<string>("");

  /**
   * 失焦自动保存：值与上次保存的相同就直接跳过，避免每点一下都发一次请求。
   * 静默失败只提示不弹错 —— 用户只是切了个焦点，不该被判为操作失败。
   */
  const saveQualityQuiet = (): void => {
    if (!product) return;
    const current = [weight, length, width, height].join(",");
    if (current === savedDimsRef.current) return;
    const numbers = [weight, length, width, height].map(Number);
    if (numbers.some((value) => !Number.isFinite(value) || value <= 0)) return;
    savedDimsRef.current = current;
    reviewQuality.mutate(
      {
        id: String(product.id),
        review: {
          weightKg: numbers[0],
          packageLength: numbers[1],
          packageWidth: numbers[2],
          packageHeight: numbers[3],
          source: qualitySource.trim() || "详情页直接修改",
          evidence: qualityEvidence.trim()
            || `操作者 ${identity?.name || "未知"} 于详情页直接修改`,
          expectedRevision: product.revision ?? 0,
        },
      },
      {
        onSuccess: () => {
          setQualityError(null);
          void detail.refetch();
        },
        onError: (error) => {
          // 存失败要把哨兵回退，否则下次失焦会误判「已保存过」不再重试
          savedDimsRef.current = "";
          const message = apiErrorMessage(error);
          setQualityError(message);
          toast.error("自动保存重量与尺寸失败", { description: message });
        },
      }
    );
  };

  const closeLightbox = (): void => setLightbox(null);
  const stepLightbox = useCallback((delta: number): void => {
    setLightbox((current) => {
      if (current === null) return current;
      const total = viewerImages.length;
      if (total === 0) return current;
      return (current + delta + total) % total;
    });
  }, [viewerImages.length]);

  // 大图模式下支持键盘左右翻页 / Esc 关闭
  useEffect(() => {
    if (lightbox === null) return;
    const handler = (event: KeyboardEvent): void => {
      if (event.key === "Escape") setLightbox(null);
      if (event.key === "ArrowLeft") stepLightbox(-1);
      if (event.key === "ArrowRight") stepLightbox(1);
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [lightbox, stepLightbox]);

  // 检测颜色值里是否还有中文（妙手 API 有时不返回颜色翻译，需要手动重触发）
  const hasChineseColors = useMemo(() => {
    if (!payload?.skuPropertyList) return false;
    const colorIds = new Set(["100000"]);
    const colorNames = new Set(["颜色", "色彩", "color", "colour", "warna"]);
    for (const prop of Array.isArray(payload.skuPropertyList) ? payload.skuPropertyList as Record<string, unknown>[] : []) {
      const dimId = String(prop.attrId ?? prop.propId ?? "");
      const dimName = String(prop.attrName ?? prop.propName ?? "").trim().toLowerCase();
      if (!colorIds.has(dimId) && !colorNames.has(dimName)) continue;
      for (const val of Array.isArray(prop.attrValueList) ? prop.attrValueList as Record<string, unknown>[] : []) {
        if (/[一-鿿]/.test(String(val.attrValue ?? ""))) return true;
      }
    }
    return false;
  }, [payload]);

  const retranslateColors = useTranslateProductColors();

  const handleRetranslateColors = async () => {
    if (!product) return;
    try {
      await retranslateColors.mutateAsync({
        id: String(product.id),
        language: product.language || "ms",
      });
      toast.success("颜色翻译完成");
      void detail.refetch();
    } catch (err) {
      toast.error("翻译颜色失败", { description: apiErrorMessage(err) });
    }
  };

  if (detail.isLoading) {
    return (
      <>
        <PageHeader title="商品详情" actions={<Button variant="ghost" icon={<ArrowLeft />} onClick={goBack}>返回</Button>} />
        <PageContent width="full" padding="p-4">
          <Card padding="normal"><SkeletonCardGrid count={1} /></Card>
        </PageContent>
      </>
    );
  }

  if (detail.isError || !product) {
    return (
      <>
        <PageHeader title="商品详情" actions={<Button variant="ghost" icon={<ArrowLeft />} onClick={goBack}>返回</Button>} />
        <PageContent width="full" padding="p-4">
          <Card padding="normal">
            <EmptyState
              title="没有找到这件商品"
              description={detail.isError ? apiErrorMessage(detail.error) : "商品可能已被删除"}
              action={{ label: "返回成品仓库", onClick: goBack }}
            />
          </Card>
        </PageContent>
      </>
    );
  }

  const readOnlyHint = isMember ? "学员只读，需要修改请联系老师" : null;

  return (
    <>
      <PageHeader
        title="商品详情"
        description={`${product.detailId} · ${product.shopName || "未关联店铺"} · ${formatCount(product.skuCount)} 个 SKU`}
        actions={
          <span className="flex items-center gap-2">
            {readOnlyHint && <span className="text-xs text-fg-muted">{readOnlyHint}</span>}
            <Button variant="ghost" icon={<ArrowLeft />} onClick={goBack}>
              返回
            </Button>
            {!isMember && (
              <Button
                variant="primary"
                icon={<Save />}
                disabled={!titleDirty}
                loading={update.isPending}
                onClick={saveTitle}
              >
                保存修改
              </Button>
            )}
          </span>
        }
      />

      <PageContent width="full" padding="p-4" scroll>
        <div className="flex flex-col gap-4">
          {/* ① 标题 */}
          <Card padding="normal">
            <div className="flex flex-wrap items-center gap-2">
              <SectionTitle>① 标题</SectionTitle>
              {product.needsRecollect && (
                <Badge variant="warning" size="sm" title={product.needsRecollectReason}>
                  需重新采集
                </Badge>
              )}
            </div>
            {isMember ? (
              <p className="mt-3 text-sm leading-6 text-fg">{product.title || "（无标题）"}</p>
            ) : (
              <div className="mt-3">
                {/* 字符数做成输入框内的计数，不再用一行小字解释
                    （负责人 2026-11-23：「这个多少字符的也可以放到框里面，
                    25–255 字符；改完点右上角「保存修改」这种解释清理掉」）。 */}
                <Field>
                  <Input
                    value={title}
                    maxLength={255}
                    suffix={`${title.length}/255`}
                    onChange={(event) => {
                      setTitle(event.currentTarget.value);
                      setTitleDirty(true);
                    }}
                  />
                </Field>
              </div>
            )}
          </Card>

          {/* ② 详情图（可点开大图） */}
          <Card padding="normal">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="flex items-center gap-2">
                <SectionTitle>② 详情图</SectionTitle>
                <Badge variant="neutral" size="sm">
                  <Images className="mr-1 size-3" aria-hidden /> {formatCount(allImages.length)} 张
                </Badge>
              </span>
              <span className="text-2xs text-fg-muted">点击任意图片查看大图，可用 ← → 翻页</span>
            </div>
            {allImages.length === 0 ? (
              <p className="mt-3 text-xs text-fg-muted">这件商品没有详情图</p>
            ) : (
              // 横向滑动而不是换行铺满：详情图动辄十几张，铺满会把后面的
              // 类目/规格/价格全部推到很下面，用户得滚很久才能看到关键信息。
              // 单行横向滚动保持这一节高度固定，鼠标滚轮/触控板左右滑都能翻。
              <div className="mt-3 -mx-1 flex gap-2 overflow-x-auto px-1 pb-2">
                {allImages.map((url, index) => (
                  <div key={`${url}-${index}`} className="group relative shrink-0">
                    <button
                      type="button"
                      onClick={() => setLightbox(index)}
                      // 右击图片 → 复制图片本身（负责人 2026-11-20）。
                      // 阻止默认菜单：默认菜单里的「图片另存为」要选路径，
                      // 运营的实际动作是「贴到别处」，复制位图更直接。
                      onContextMenu={(event) => {
                        event.preventDefault();
                        void copyImageToClipboard(url);
                      }}
                      className={cn(
                        "relative aspect-square w-[132px] overflow-hidden rounded-sm border border-border bg-canvas-inset",
                        "transition-shadow hover:shadow-md focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-600/40"
                      )}
                      title={`第 ${index + 1} 张（右击复制图片）`}
                    >
                      {/* 格子只有 132px，用 200x200 的 thumbs（平均 8.3 KB）。
                          之前用 900px 中等图（92 KB）是 11 倍浪费：详情页 17 张
                          合计 1.5 MB，改后只要 140 KB。
                          逐级回退：thumbs → 原图（服务器可能还没生成派生图）。 */}
                      <RemoteImage
                        src={thumbImageUrl(url) || url}
                        fallbackSrc={url}
                        className="size-full object-cover"
                      />
                      {index === 0 && (
                        <span className="absolute left-1 top-1 rounded-xs bg-brand-600/90 px-1 py-0.5 text-[10px] font-medium text-white">
                          主图
                        </span>
                      )}
                    </button>
                    {/* × 删除按钮：只在详情图上显示（非主图），管理员/老师才能用 */}
                    {index > 0 && !isMember && (
                      <button
                        type="button"
                        title="删除此图"
                        disabled={patchImages.isPending}
                        onClick={(e) => { e.stopPropagation(); deleteDetailImage(url); }}
                        className={cn(
                          "absolute right-0.5 top-0.5 z-10 grid size-5 place-items-center rounded-full",
                          "bg-inverse/80 text-fg-inverse opacity-0 transition-opacity duration-fast",
                          "hover:bg-danger-600 group-hover:opacity-100",
                          "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-danger-600/50 focus-visible:opacity-100"
                        )}
                      >
                        <X className="size-3" strokeWidth={2.5} />
                      </button>
                    )}
                  </div>
                ))}
              </div>
            )}
          </Card>

          {/* ③ 类目：单独一行，做成妙手那种三栏联动，内嵌不弹窗 */}
          <Card padding="normal">
            <SectionTitle>③ 类目</SectionTitle>
            <div className="mt-3">
              {isMember ? (
                <span className="inline-flex items-center gap-1.5 rounded-sm bg-canvas-inset px-2 py-1 text-sm text-fg">
                  <Tag className="size-3.5 text-fg-muted" aria-hidden strokeWidth={1.75} />
                  {categoryLabel || product.categoryName || "未设置"}
                </span>
              ) : (
                <>
                  {/* 常态只显示当前类目；点一下才展开三栏选择器。
                      妙手也是这么做的：选择器常驻会把整页拉得很长。 */}
                  <button
                    type="button"
                    onClick={() => setCategoryOpen((open) => !open)}
                    className={cn(
                      "inline-flex max-w-full items-center gap-1.5 rounded-sm border px-2 py-1 text-sm",
                      "transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-600/40",
                      categoryOpen
                        ? "border-brand-600/50 bg-brand-50 text-brand-700"
                        : "border-border bg-canvas-inset text-fg hover:border-brand-600/40",
                    )}
                    aria-expanded={categoryOpen}
                    title={categoryOpen ? "收起类目选择" : "点击修改类目"}
                  >
                    <Tag className="size-3.5 shrink-0 text-fg-muted" aria-hidden strokeWidth={1.75} />
                    <span className="min-w-0 truncate">
                      {categoryLabel || "未设置"}
                    </span>
                    {categoryOpen ? (
                      <ChevronUp className="size-3.5 shrink-0" aria-hidden strokeWidth={2} />
                    ) : (
                      <ChevronDown className="size-3.5 shrink-0" aria-hidden strokeWidth={2} />
                    )}
                  </button>
                  {categoryOpen && (
                    <div className="mt-3">
                      <CategoryPicker
                        tree={(categoryTree.data?.tree ?? []) as PickerNode[]}
                        value={product.cid || null}
                        onChange={(nextCid) => {
                          if (!nextCid || nextCid === product.cid) return;
                          batchCategory.mutate(
                            {
                              ids: [String(product.id)],
                              cid: nextCid,
                              expectedRevisions:
                                typeof product.revision === "number"
                                  ? { [String(product.id)]: product.revision }
                                  : undefined,
                            },
                            {
                              onSuccess: () => {
                                toast.success("类目已更新");
                                setCategoryOpen(false);
                                void detail.refetch();
                              },
                              onError: (error) => toast.error("改类目失败", {
                                description: apiErrorMessage(error),
                              }),
                            },
                          );
                        }}
                      />
                    </div>
                  )}
                </>
              )}
            </div>
            {categoryTree.isLoading && !isMember && (
              <p className="mt-2 text-2xs text-fg-muted">正在加载类目树…</p>
            )}
            {isMember && (
              <p className="mt-2 text-2xs text-fg-muted">类目由老师设置</p>
            )}
          </Card>

          {/* ④ SKU 颜色 / 尺码 */}
          <Card padding="normal">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <SectionTitle>④ 规格（颜色 / 尺码）</SectionTitle>
              <span className="flex items-center gap-2">
                {/* 颜色还是中文时，提供一键翻译入口（老师/管理员可见） */}
                {!isMember && hasChineseColors && (
                  <Button
                    size="sm"
                    variant="secondary"
                    icon={<Languages className="size-3.5" />}
                    loading={retranslateColors.isPending}
                    onClick={handleRetranslateColors}
                  >
                    翻译颜色
                  </Button>
                )}
                <Badge variant="neutral" size="sm">{formatCount(product.skuCount)} 个 SKU</Badge>
              </span>
            </div>
            {dimensions.length === 0 ? (
              <p className="mt-3 text-xs text-fg-muted">这件商品没有规格信息</p>
            ) : (
              <div className="mt-3 flex flex-col gap-4">
                {dimensions.map((dimension) => {
                  // 有图的维度（颜色）用大图卡片，无图的（尺码）用小胶囊
                  const hasImages = dimension.values.some((value) => value.imageUrl);
                  return (
                    <div key={dimension.name}>
                      <p className="text-2xs font-medium text-fg-secondary">{dimension.name}</p>
                      {hasImages ? (
                        <div className="mt-2 flex flex-wrap gap-3">
                          {dimension.values.map((value) => (
                            <div
                              key={value.label}
                              className="flex w-20 flex-col items-center gap-1.5"
                            >
                              <div className="relative">
                                <button
                                  type="button"
                                  onClick={() => {
                                    if (value.imageUrl) openInViewer(value.imageUrl);
                                  }}
                                  aria-label={`放大查看 ${value.label}`}
                                  className={cn(
                                    "size-20 overflow-hidden rounded-sm border border-border bg-canvas-inset",
                                    value.imageUrl && "transition-transform hover:scale-105 cursor-zoom-in"
                                  )}
                                  disabled={!value.imageUrl}
                                >
                                  {value.imageUrl ? (
                                    <RemoteImage
                                      src={thumbImageUrl(value.imageUrl) || value.imageUrl}
                                      fallbackSrc={value.imageUrl}
                                      className="size-full object-cover"
                                    />
                                  ) : null}
                                </button>
                                {/* 删除该规格值（2026-12-05）。
                                    #
                                    # 负责人原话：「这个颜色怎么删除为什么还有这种」——
                                    # 妙手侧一个商品自带 8 个颜色 SKU，程序只翻译不增删，
                                    # 而本页原来只读展示，没有任何删除入口。
                                    #
                                    # 删的是 payload.skuPropertyList 里这个 attrValue，
                                    # 走 PATCH /warehouse/{id}/images（只改本地，不推上游）。
                                    # 注意：重新从妙手拉详情会带回原值，除非妙手侧也删。 */}
                                <button
                                  type="button"
                                  onClick={() => removeSkuValue(dimension.name, value.label)}
                                  disabled={patchImages.isPending}
                                  aria-label={`删除规格值 ${value.label}`}
                                  title={`删除「${value.label}」`}
                                  className={cn(
                                    "absolute -right-1.5 -top-1.5 grid size-5 place-items-center rounded-full",
                                    "border border-border bg-surface text-fg-muted shadow-1",
                                    "transition-colors hover:border-danger-600 hover:bg-danger-600 hover:text-white",
                                    "disabled:cursor-not-allowed disabled:opacity-50",
                                  )}
                                >
                                  <X className="size-3" strokeWidth={2.5} />
                                </button>
                              </div>
                              <span className="line-clamp-2 text-center text-2xs leading-4 text-fg">
                                {value.label}
                              </span>
                            </div>
                          ))}
                        </div>
                      ) : (
                        <div className="mt-2 flex flex-wrap gap-2">
                          {dimension.values.map((value) => (
                            <span
                              key={value.label}
                              className="inline-flex items-center gap-1 rounded-sm border border-border bg-surface pl-2 pr-1 py-1 text-xs text-fg"
                            >
                              {value.label}
                              {/* 尺码等无图维度也能删（2026-12-05，同颜色） */}
                              <button
                                type="button"
                                onClick={() => removeSkuValue(dimension.name, value.label)}
                                disabled={patchImages.isPending}
                                aria-label={`删除规格值 ${value.label}`}
                                title={`删除「${value.label}」`}
                                className={cn(
                                  "grid size-4 place-items-center rounded-full text-fg-muted",
                                  "transition-colors hover:bg-danger-600 hover:text-white",
                                  "disabled:cursor-not-allowed disabled:opacity-50",
                                )}
                              >
                                <X className="size-2.5" strokeWidth={2.5} />
                              </button>
                            </span>
                          ))}
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            )}
          </Card>

          {/* ⑤ 价格 */}
          <Card padding="normal">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <SectionTitle>⑤ 价格</SectionTitle>
              <span className="inline-flex items-center gap-1 text-2xs text-fg-muted">
                <Wallet className="size-3" aria-hidden strokeWidth={1.75} />
                采购价 {product.purchaseCurrency || "CNY"}
              </span>
            </div>
            {/* 固定高度 + 内部纵向滚动：一个 24 SKU 的商品能列出 24 行，
                全部铺开会把重量尺寸挤到屏幕外。给个框在里面滚，页面上
                其它信息的位置就稳定了。列宽用 table-fixed + 百分比均分，
                不同商品 SKU 数量不同也不会左右跳动。 */}
            <div className="mt-3 max-h-[320px] overflow-y-auto rounded-md border border-border-subtle">
              {priceData.rows.length === 0 ? (
                <p className="p-3 text-xs text-fg-muted">没有可展示的 SKU 价格</p>
              ) : (
                <table className="w-full table-fixed text-sm">
                  <thead className="sticky top-0 bg-canvas-inset">
                    <tr className="border-b border-border-subtle text-left text-2xs text-fg-muted">
                      {priceData.dimNames.map((name) => (
                        <th key={name} className="py-2 pl-3 pr-3 font-medium">{name}</th>
                      ))}
                      <th className="py-2 pl-3 pr-3 font-medium">拿货价</th>
                      <th className="py-2 pl-3 pr-3 font-medium">库存</th>
                      <th className="py-2 pl-3 pr-3 font-medium text-fg-muted">商品SKU</th>
                    </tr>
                  </thead>
                  <tbody>
                    {priceData.rows.map((row, i) => (
                      <tr key={i} className="border-b border-border-subtle/60 last:border-0">
                        {row.dims.map((dim, j) => (
                          <td key={j} className="truncate py-2.5 pl-3 pr-3 text-fg">{dim || "—"}</td>
                        ))}
                        <td className="num truncate py-2.5 pl-3 pr-3 text-fg">{row.purchasePrice || "—"}</td>
                        <td className="num truncate py-2.5 pl-3 pr-3 text-fg">{row.stock}</td>
                        <td className="num truncate py-2.5 pl-3 pr-3 text-xs text-fg-muted">{row.skuCode || "—"}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </div>
            <div className="mt-3 flex flex-wrap items-center gap-4 border-t border-border-subtle pt-3 text-xs">
              <span className="text-fg-muted" title="SKU 拿货价，未套定价模板；售价在导入/发布时按模板计算">
                拿货价区间：
                <span className="num ml-1 font-medium text-fg">
                  {formatPrice(product.purchasePriceMin, {
                    currency: product.purchaseCurrency,
                    withSymbol: false,
                  })}
                  {product.purchasePriceMin !== product.purchasePriceMax &&
                    ` – ${formatPrice(product.purchasePriceMax, {
                      currency: product.purchaseCurrency,
                      withSymbol: false,
                    })}`}
                </span>
              </span>
            </div>
          </Card>

          {/* ⑦ 尺码图：放在最下面。尺寸不固定（方形/长条），
              按原始比例显示，外层容器只限制最大高度不强行拉伸。 */}
          <Card padding="normal">
            <div className="flex items-center justify-between gap-2">
              <SectionTitle>⑥ 尺码图</SectionTitle>
              <Ruler className="size-3.5 text-fg-muted" aria-hidden strokeWidth={1.75} />
            </div>
            {(() => {
              const chart = String(payload?.sizeChart ?? "");
              if (!chart) {
                return <p className="mt-3 text-xs text-fg-muted">未上传尺码图</p>;
              }
              // 尺码图只是「扫一眼确认有这张表」，不需要占半个屏幕
              // （负责人 2026-11-24：「根本用不了这么大，直接和详情图差不多
              // 大小就可以了」）。做成和画廊同尺寸的格子，点开再看大图。
              const thumb = thumbImageUrl(chart) || chart;
              return (
                <button
                  type="button"
                  onClick={() => openInViewer(chart)}
                  className="mt-3 block size-[132px] overflow-hidden rounded-sm border border-border bg-canvas-inset transition-shadow hover:shadow-md"
                  title="点击查看大图"
                >
                  <RemoteImage
                    src={thumb}
                    fallbackSrc={chart}
                    className="size-full object-cover"
                  />
                </button>
              );
            })()}
          </Card>

          {/* ⑧ 重量与尺寸：老师直接在这张卡里改，学员只读 */}
          <Card padding="normal">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <SectionTitle>⑦ 重量与尺寸</SectionTitle>
              {product.qualityReview && (
                <Badge variant="success" size="sm">
                  已核验 · {product.qualityReview.verifiedByOperatorName}
                </Badge>
              )}
            </div>
            {isMember ? (
              <dl className="mt-3 flex flex-col gap-2.5">
                <div className="flex items-baseline justify-between gap-3">
                  <dt className="text-2xs text-fg-muted">包裹重量</dt>
                  <dd className="num text-lg font-semibold text-fg">
                    {payload?.weight ? `${String(payload.weight)} kg` : "—"}
                  </dd>
                </div>
                <div className="flex items-baseline justify-between gap-3 border-t border-border-subtle pt-2.5">
                  <dt className="text-2xs text-fg-muted">包裹尺寸（长×宽×高）</dt>
                  <dd className="num text-lg font-semibold text-fg">
                    {[payload?.packageLength, payload?.packageWidth, payload?.packageHeight]
                      .map((value) => (value === undefined || value === null || value === "" ? "—" : String(value)))
                      .join(" × ")}
                    <span className="ml-1 text-xs font-normal text-fg-muted">cm</span>
                  </dd>
                </div>
              </dl>
            ) : (
              <>
                <div className="mt-3 grid grid-cols-2 gap-3 sm:grid-cols-4">
                  {/* 改完就自动保存（负责人 2026-11-23：「修改好就自动保存了
                      不需要再点击一次」）。失焦即提交，不用再点按钮。 */}
                  <Field label="重量（kg）" required>
                    <Input type="number" min="0" step="0.001" value={weight}
                      onChange={(event) => setWeight(event.currentTarget.value)}
                      onBlur={saveQualityQuiet} suffix="kg" />
                  </Field>
                  <Field label="长（cm）" required>
                    <Input type="number" min="0" step="0.1" value={length}
                      onChange={(event) => setLength(event.currentTarget.value)}
                      onBlur={saveQualityQuiet} suffix="cm" />
                  </Field>
                  <Field label="宽（cm）" required>
                    <Input type="number" min="0" step="0.1" value={width}
                      onChange={(event) => setWidth(event.currentTarget.value)}
                      onBlur={saveQualityQuiet} suffix="cm" />
                  </Field>
                  <Field label="高（cm）" required>
                    <Input type="number" min="0" step="0.1" value={height}
                      onChange={(event) => setHeight(event.currentTarget.value)}
                      onBlur={saveQualityQuiet} suffix="cm" />
                  </Field>
                </div>
                {qualityError && <div className="mt-3"><InlineError>{qualityError}</InlineError></div>}

              </>
            )}
          </Card>

          {/* ⑨ 1688 货源链接（负责人 2026-11-20）
              —— 这是采购员出单后真正要照着买的那个链接。
              载体生成时用的链接来自池子轮换，跟商品真实货源无关，
              所以这里必须能看到、能改对。老师与管理员可改，学员只读。 */}
          <SourceLinkCard product={product} onSaved={() => void detail.refetch()} />
        </div>
      </PageContent>

      {/* 大图查看器：点击详情图后打开，左右翻页、Esc 关闭 */}
      {lightbox !== null && viewerImages[lightbox] && (
        <div
          role="dialog"
          aria-modal="true"
          aria-label="查看大图"
          className="fixed inset-0 z-50 flex items-center justify-center bg-inverse/85 p-4 backdrop-blur-sm"
          onClick={closeLightbox}
        >
          <button
            type="button"
            className="absolute right-4 top-4 inline-flex size-9 items-center justify-center rounded-full bg-white/10 text-white hover:bg-white/20"
            onClick={closeLightbox}
            aria-label="关闭"
          >
            <X className="size-5" />
          </button>
          {viewerImages.length > 1 && (
            <>
              <button
                type="button"
                className="absolute left-4 inline-flex size-10 items-center justify-center rounded-full bg-white/10 text-white hover:bg-white/20"
                onClick={(event) => {
                  event.stopPropagation();
                  stepLightbox(-1);
                }}
                aria-label="上一张"
              >
                <ChevronLeft className="size-6" />
              </button>
              <button
                type="button"
                className="absolute right-4 inline-flex size-10 items-center justify-center rounded-full bg-white/10 text-white hover:bg-white/20"
                onClick={(event) => {
                  event.stopPropagation();
                  stepLightbox(1);
                }}
                aria-label="下一张"
              >
                <ChevronRight className="size-6" />
              </button>
            </>
          )}
          <div
            className="max-h-[88vh] max-w-[92vw] overflow-hidden"
            onClick={(event) => event.stopPropagation()}
          >
            <img
              src={viewerImages[lightbox]}
              alt={`第 ${lightbox + 1} 张`}
              referrerPolicy="no-referrer"
              // 大图里右击也直接复制图片（负责人 2026-11-20）
              onContextMenu={(event) => {
                event.preventDefault();
                void copyImageToClipboard(viewerImages[lightbox] ?? "");
              }}
              title="右击复制图片"
              className="max-h-[88vh] max-w-[92vw] rounded-md object-contain"
            />
            <p className="mt-2 text-center text-xs text-white/70">
              {lightbox + 1} / {viewerImages.length}
            </p>
          </div>
        </div>
      )}
    </>
  );
}
