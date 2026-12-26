// features/auth —— 连接妙手（api.md §1）
// 未连接：全屏引导（AppID / AppSecret，错误就地显示）。
// 已连接：顶部账号名 + 店铺下拉（AccountSwitcher，挂在标题栏右侧）。

import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { ArrowRight, KeyRound, Link2, Pencil, Trash2 } from "lucide-react";
import { motion, useReducedMotion } from "framer-motion";
import { fadeUp, ease } from "@/lib/motion";
import { cn } from "@/lib/utils";
import { ApiError, api, apiErrorMessage } from "@/lib/api";
import { useAuthStatus, useConnectAccount, useSelectAccount, useOperators, useShops, useSoftwareLogin, useEmailCodeLogin, useRequestEmailCodeLogin, useSoftwareRegister, useRequestRegistrationCode, useCompletePasswordSetup, useInitializeSoftwareCredentials, useRequestPasswordReset, useConfirmPasswordReset, useWorkflowDefaults, useRenameAccount, useDeleteAccount } from "@/lib/queries";
import { lastLoginIdentifier, rememberLoginIdentifier, setOperator, useOperatorIdentity } from "@/lib/operator";
import { useSessionStore } from "@/features/stores";
import { normalizeEmailForVerification } from "@/features/auth/emailBinding.mjs";
import {
  EMAIL_CODE_RESEND_COOLDOWN_SECONDS,
  retryAfterSecondsFromError,
  validateSoftwareLogin,
} from "@/features/auth/authFormHelpers.mjs";
import { useEmailCodeCooldown } from "@/features/auth/useEmailCodeCooldown";
import {
  Badge,
  Button,
  Card,
  CardTitle,
  Checkbox,
  ConfirmDialog,
  Dialog,
  DropdownSelect,
  ErrorState,
  Field,
  IconButton,
  InlineError,
  Input,
  Skeleton,
  StatusBadge,
  Switch,
  toast,
} from "@/components/ui";
import { PageContent, PageHeader } from "@/components/layout";

/* ------------------------------------------------------------------ *
 * 账号 + 店铺切换（已连接时显示的「账号切换」控件）
 *
 * 左侧账号做成下拉：GET /auth/status 的 accounts 已经有全部已保存账号，
 * 选中即 POST /auth/select {accountId}，仅切换本人上下文，不改变绑定，
 * 下面的店铺下拉会跟着换一批。老版顶部只有一个只读的账号徽章，这里做成可切。
 * ------------------------------------------------------------------ */

export interface AccountSwitcherProps {
  /** 紧凑模式：用在页面工具条里（无外框、字号更小） */
  compact?: boolean;
  /** 锁定账号与店铺，避免自动化运行时把任务归属切换到其他账号 */
  disabled?: boolean;
  className?: string;
}

/** 「只看我绑定的账号」偏好（2026-12-26）。 */
const ONLY_MINE_STORAGE_KEY = "account_scope_only_mine";

export function AccountSwitcher({ compact = false, disabled = false, className }: AccountSwitcherProps = {}) {
  // 单机模式：本机令牌就能读连接状态，不必先登录软件账号。
  const { data: status } = useAuthStatus(true);
  const selectAccount = useSelectAccount();
  const currentShopId = useSessionStore((state) => state.currentShopId);
  const currentShopAccountId = useSessionStore((state) => state.currentShopAccountId);
  const setCurrentShop = useSessionStore((state) => state.setCurrentShop);
  const syncCurrentShopFromStorage = useSessionStore(
    (state) => state.syncCurrentShopFromStorage);
  const connected = status?.connected ?? false;
  const activeAccountId = status?.accountId ?? null;

  // ## 「只看我绑定的账号」（2026-12-26 负责人）
  //
  // 现场：管理员账号的账号下拉里能看到**其他人绑定的**账号（姓名 + 站点都能看到），
  // 负责人要一个开关：「切换就只能看到我这个账号绑定的账号，就在名字前面加一个切换按键」。
  //
  // 后端 `account_summaries` 里管理员/老师才带 `ownerOperatorId` /
  // `boundByOperatorId`（学员只看到自己那份，所以那边不需要这个开关）。
  // 这里按「owner 或 boundBy 是我」过滤；**当前选中的账号永远保留**，
  // 否则一旦切到别人账号再打开开关，下拉会变成空的。
  const identity = useOperatorIdentity();
  const myOperatorId = identity?.id ?? null;
  const [onlyMine, setOnlyMine] = useState<boolean>(() => {
    try {
      return localStorage.getItem(ONLY_MINE_STORAGE_KEY) === "1";
    } catch {
      return false;
    }
  });
  const changeOnlyMine = (next: boolean): void => {
    setOnlyMine(next);
    try {
      localStorage.setItem(ONLY_MINE_STORAGE_KEY, next ? "1" : "0");
    } catch {
      /* 存不进去不影响使用 */
    }
  };
  const allAccounts = useMemo(() => status?.accounts ?? [], [status?.accounts]);
  // 有归属信息时才值得给这个开关（学员那侧后端不返回归属字段）
  const scopeToggleAvailable = allAccounts.some(
    (account) => account.ownerOperatorId || account.boundByOperatorId);
  const visibleAccounts = useMemo(() => {
    if (!onlyMine || !myOperatorId) return allAccounts;
    return allAccounts.filter((account) => (
      account.ownerOperatorId === myOperatorId
      || account.boundByOperatorId === myOperatorId
      || account.id === activeAccountId
    ));
  }, [allAccounts, onlyMine, myOperatorId, activeAccountId]);

  // 登录/切换账号时回源一次店铺列表（2026-12-11）。
  //
  // 这里是 `currentShopId` 的源头：下面那个 effect 用 `shops[0]` 初始化
  // 当前店铺，而全软件的认领、发布、自动化都用这个 session 值。
  // 之前这里是 `refresh=false` —— 缓存里有东西就永远返回旧列表，
  // 妙手侧新开的店铺**永远不会**出现在下拉框里（实测 34 个账号的缓存
  // 全部过期，最短 80 分钟，最长 42 天）。
  //
  // 带 `refresh=1` 只影响打开软件/切账号这一次请求，之后页面间的切换
  // 仍是正常缓存（staleTime 60 秒），不给日常操作增加任何延迟。
  const { data: shopsData } = useShops(status?.accountId, {
    enabled: connected,
    refresh: connected,
  });

  const shops = shopsData?.shops ?? [];
  const switchDisabled = disabled || selectAccount.isPending;

  // 账号一确定就先按账号恢复存档里的店铺；存档记的是别的账号的店铺时
  // 会被判为无效（这就是「切账号后默认认领到别人店里」的根因）。
  useEffect(() => {
    if (!connected) return;
    syncCurrentShopFromStorage(activeAccountId);
  }, [connected, activeAccountId, syncCurrentShopFromStorage]);

  // 首次拿到店铺列表时默认选中第一家有货权的店铺。
  // 归属不一致（currentShopAccountId ≠ 当前账号）同样视为未选。
  useEffect(() => {
    if (!connected) {
      if (currentShopId !== null) setCurrentShop(null, null);
      return;
    }
    if (shops.length === 0) return;
    const sameAccount = currentShopAccountId === activeAccountId;
    const exists = sameAccount && shops.some((shop) => shop.shopId === currentShopId);
    if (!exists) setCurrentShop(shops[0].shopId, activeAccountId);
  }, [
    connected, shops, currentShopId, currentShopAccountId, activeAccountId,
    setCurrentShop,
  ]);

  if (!connected) return null;

  const accountOptions = visibleAccounts.map((account) => ({
    value: account.id,
    label: account.name,
  }));

  const shopOptions = shops.map((shop) => ({
    value: shop.shopId,
    label: shop.name,
    description: shop.siteName || shop.site,
  }));

  return (
    <div className={cn("flex items-center gap-2", className)}>
      {/* 账号切换。 */}
      {accountOptions.length > 0 ? (
        <DropdownSelect
          size="sm"
          className={compact ? "w-[124px]" : "w-[148px]"}
          disabled={switchDisabled}
          value={status?.accountId ?? null}
          /* 「只看我」开关放进账号下拉最上面（2026-12-26 负责人），不在外面占位置 */
          header={scopeToggleAvailable ? (
            <Switch
              checked={onlyMine}
              onChange={changeOnlyMine}
              disabled={disabled}
              label="只看我"
              aria-label="只看我绑定的账号"
              className="h-6 text-[12px] leading-5 [&>span:last-child]:text-[12px] [&>span:last-child]:text-fg-secondary"
            />
          ) : undefined}
          onChange={(accountId) => {
            if (!accountId || accountId === status?.accountId) return;
            const target = (status?.accounts ?? []).find((item) => item.id === accountId);
            selectAccount.mutate(
              accountId,
              {
                onSuccess: (result) => {
                  // 必须带上新账号 id：不带的话存档里会留一个没有归属的
                  // shopId，下次再切账号就会被误认成「本账号选过的店」。
                  setCurrentShop(
                    result.shops[0]?.shopId ?? null, result.accountId ?? accountId);
                  toast.success(`已切换到「${target?.name ?? accountId}」`, {
                    description: "正在核对新账号的商品与店铺数据",
                  });
                },
                onError: (error) =>
                  toast.error("切换账号失败", { description: apiErrorMessage(error) }),
              }
            );
          }}
          options={accountOptions}
          placeholder={accountOptions.length === 1 ? "当前妙手账号" : "切换账号"}
          searchable={accountOptions.length > 1}
          searchPlaceholder="搜索账号名"
          aria-label="切换账号"
          emptyText="没有匹配的账号"
        />
      ) : (
        <span className="flex items-center gap-1.5 text-xs leading-[18px] text-fg-secondary">
          {!compact && (
            <span className="grid size-5 place-items-center rounded-full bg-brand-100 text-[10px] font-medium text-brand-800">
              {Array.from(status?.connectionName ?? "妙")[0]}
            </span>
          )}
          <span className="max-w-[120px] truncate font-medium">
            {status?.connectionName ?? "已连接"}
          </span>
        </span>
      )}

      <span aria-hidden className="h-4 w-px bg-border" />

      {/* 店铺切换 */}
      <DropdownSelect
        size="sm"
        className={compact ? "w-[148px]" : "w-[188px]"}
        disabled={switchDisabled}
        value={currentShopId}
        onChange={(shopId) => {
          setCurrentShop(shopId, activeAccountId);
          const shop = shops.find((item) => item.shopId === shopId);
          toast.info(`已切换到「${shop?.name ?? shopId}」`);
        }}
        options={shopOptions}
        placeholder={shops.length === 0 ? "加载店铺…" : "选择店铺"}
        searchable
        searchPlaceholder="搜索店铺名 / 站点"
        aria-label="当前店铺"
        emptyText="没有匹配的店铺"
      />
    </div>
  );
}

/* ------------------------------------------------------------------ *
 * 连接页（/unlock）
 * ------------------------------------------------------------------ */

interface FormErrors {
  appId?: string;
  appSecret?: string;
  /** 账号名称填错（例如把 MCP 密钥贴进来了）。 */
  name?: string;
  form?: string;
}

export function UnlockPage() {
  const navigate = useNavigate();
  const location = useLocation();
  const reduced = useReducedMotion();
  const appIdField = useId();
  const secretField = useId();
  const nameField = useId();

  // 单机模式：本机令牌就能读连接状态，不必先登录软件账号。
  // 注意：这里**不**再用 useOperatorIdentity 做门控 —— 未登录也要能看连接状态。
  const { data: status, isLoading, isError, error, refetch, isFetching } = useAuthStatus(true);
  const connect = useConnectAccount();
  const identity = useOperatorIdentity();
  const { data: operatorsData } = useOperators({ enabled: Boolean(identity) });
  const role = operatorsData?.current?.role ?? identity?.role;
  const canBindForStudent = role === "admin" || role === "teacher";
  const { data: deploymentSettings } = useWorkflowDefaults(identity?.id ?? null, canBindForStudent);
  const deploymentModeReady = !canBindForStudent || typeof deploymentSettings?.sharedMode === "boolean";
  const [appId, setAppId] = useState("");
  const [appSecret, setAppSecret] = useState("");
  const [rememberName, setRememberName] = useState("");
  const [errors, setErrors] = useState<FormErrors>({});

  const connected = status?.connected ?? false;
  const accounts = useMemo(() => status?.accounts ?? [], [status?.accounts]);

  /* 改名 / 删除（2026-11-27）。后端 PATCH /auth/accounts/{id}、
     DELETE /auth/accounts/{id} 一直都有，前端从来没接 —— 连错账号或名字重了
     只能断开重连，而删号是不可逆操作，更不该只活在接口里。 */
  const renameAccount = useRenameAccount();
  const deleteAccount = useDeleteAccount();
  const [pendingDelete, setPendingDelete] = useState<{ id: string; name: string } | null>(null);

  /* 妙手 MCP（2026-12-24）：绑在连接妙手这里 —— 账号凭据里一个 MCP 密钥输入框，
     已保存账号的铅笔（编辑）弹窗里也能改名字和 MCP 密钥。 */
  const [mcpKey, setMcpKey] = useState("");
  const [mcpBoundIds, setMcpBoundIds] = useState<string[]>([]);

  const loadMcp = useCallback(async (): Promise<void> => {
    try {
      const list = await api.get<{ accounts: { accountId: string }[] }>("/mcp/accounts");
      setMcpBoundIds((list.accounts ?? []).map((item) => item.accountId));
    } catch {
      /* 列不出来不影响别的 */
    }
  }, []);

  useEffect(() => { void loadMcp(); }, [loadMcp]);

  // 编辑（铅笔）：弹窗里改名字 + 贴 MCP 密钥
  const [editTarget, setEditTarget] = useState<{ id: string; name: string } | null>(null);
  const [editName, setEditName] = useState("");
  const [editMcpKey, setEditMcpKey] = useState("");
  const [savingEdit, setSavingEdit] = useState(false);
  const editNameField = useId();

  const openEdit = (account: { id: string; name: string }): void => {
    setEditTarget(account);
    setEditName(account.name);
    setEditMcpKey("");
  };

  const submitEdit = async (): Promise<void> => {
    if (!editTarget) return;
    const name = editName.trim();
    if (!name) return;
    // 账号名称不能是密钥（2026-12-26）：同连接表单那条校验
    if (name.length > 24 && !/[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]/.test(name)) {
      toast.error("账号名称看起来像密钥", { description: "请填一个给人看的名（例如「吴丽玲」）" });
      return;
    }
    if (editMcpKey.trim() && name === editMcpKey.trim()) {
      toast.error("账号名称不能填 MCP 密钥", { description: "名称在上面，密钥在下面，两格别填反" });
      return;
    }
    setSavingEdit(true);
    try {
      if (name !== editTarget.name) {
        await renameAccount.mutateAsync({ accountId: editTarget.id, name });
      }
      if (editMcpKey.trim()) {
        const data = await api.post<{ hint: string; toolCount: number }>(
          "/mcp/key", { accountId: editTarget.id, key: editMcpKey.trim() }, { timeoutMs: 60_000 });
        toast.success("MCP 密钥已保存", { description: `连接成功，共 ${data.toolCount} 个工具` });
        await loadMcp();
      }
      toast.success("已保存");
      setEditTarget(null);
    } catch (caught) {
      toast.error("保存失败", { description: apiErrorMessage(caught) });
    } finally {
      setSavingEdit(false);
    }
  };

  const redirectTo = useMemo(() => {
    const state = location.state as { from?: string } | null;
    const fallback = role === "member" ? "/warehouse" : "/automation";
    return state?.from && state.from !== "/unlock" ? state.from : fallback;
  }, [location.state, role]);

  // 已连接时自动进入目标页。
  // 但从侧栏主动点「连接妙手」进来（没有 from）时不能弹回 —— 那样用户永远
  // 打不开这一页去换账号，表现就是「点了没反应」。
  useEffect(() => {
    const state = location.state as { from?: string } | null;
    if (connected && state?.from && state.from !== "/unlock") {
      navigate(redirectTo, { replace: true });
    }
  }, [connected, navigate, redirectTo, location.state]);


  const submit = (): void => {
    const next: FormErrors = {};
    const trimmedId = appId.trim();
    const trimmedSecret = appSecret.trim();
    if (!trimmedId) next.appId = "请填写 AppID";
    else if (trimmedId.length > 256) next.appId = "AppID 不能超过 256 个字符";
    if (!trimmedSecret) next.appSecret = "请填写 AppSecret";
    else if (trimmedSecret.length > 512) next.appSecret = "AppSecret 不能超过 512 个字符";
    // 账号名称不是密钥（2026-12-26）：字号很长的纯 ASCII 串基本是 MCP 密钥 /
    // AppSecret 贴错格子了。名字里允许中文、字母、数字、空格和常见符号，
    // 但不允许 24 字以上的纯 ASCII 长串。
    const trimmedName = rememberName.trim();
    if (trimmedName && trimmedName.length > 24 && !/[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]/.test(trimmedName)) {
      next.name = "账号名称看起来像密钥，请填一个给人看的名（例如「吴丽玲」）";
    } else if (mcpKey.trim() && trimmedName && trimmedName === mcpKey.trim()) {
      next.name = "账号名称不能填 MCP 密钥";
    }
    if (!deploymentModeReady) next.form = "正在确认服务器连接模式，请稍后重试";
    setErrors(next);
    if (Object.keys(next).length > 0) return;

    const name = rememberName.trim();
    connect.mutate(
      {
        appId: trimmedId,
        appSecret: trimmedSecret,
        name: name ? name : null,
        save: true,
        autoScan: true,
      },
      {
        onSuccess: async (result) => {
          setAppSecret("");
          if (mcpKey.trim() && result.accountId) {
            try {
              const saved = await api.post<{ hint: string; toolCount: number }>(
                "/mcp/key", { accountId: result.accountId, key: mcpKey.trim() }, { timeoutMs: 60_000 });
              setMcpKey("");
              toast.success("MCP 密钥已保存", { description: `连接成功，共 ${saved.toolCount} 个工具` });
              await loadMcp();
            } catch (caught) {
              toast.error("MCP 密钥校验失败", { description: apiErrorMessage(caught) });
            }
          }
          toast.success(`已连接「${result.connectionName ?? trimmedId.slice(-4)}」`, {
            description: `共 ${result.shopsCount} 个店铺，凭据有效`,
          });
          navigate(redirectTo, { replace: true });
        },
        onError: (mutationError) => {
          const message = apiErrorMessage(mutationError);
          setErrors({ form: message });
          const code = mutationError instanceof ApiError ? mutationError.code : null;
          if (code === "UPSTREAM_ERROR") {
            toast.error("妙手拒绝了这组凭据", { description: message });
          } else if (code === "CONFLICT_BUSY") {
            toast.warning("有商品批次正在运行", { description: message });
          } else {
            toast.error("连接失败", { description: message });
          }
        },
      }
    );
  };

  // 已有保存账号时，允许一键用已保存凭据重连
  const reconnect = (accountId: string): void => {
    if (!deploymentModeReady) {
      setErrors({ form: "正在确认服务器连接模式，请稍后重试" });
      return;
    }
    setErrors({});
    connect.mutate(
      { accountId },
      {
        onSuccess: (result) => {
          toast.success(`已连接「${result.connectionName ?? accountId}」`);
          navigate(redirectTo, { replace: true });
        },
        onError: (mutationError) => {
          setErrors({ form: apiErrorMessage(mutationError) });
        },
      }
    );
  };

  if (isLoading) {
    return (
      <>
        <PageHeader title="连接妙手" />
        <PageContent width="form">
          <div className="mt-4 space-y-3">
            <Skeleton className="h-6 w-40" />
            <Skeleton className="h-44 w-full" rounded="rounded-lg" />
          </div>
        </PageContent>
      </>
    );
  }

  if (isError) {
    return (
      <div className="grid min-h-0 flex-1 place-items-center bg-canvas p-8">
        <div className="w-full max-w-[520px] space-y-4">
          <Card padding="normal">
            <ErrorState
              title="读取连接状态失败"
              description={apiErrorMessage(error)}
              errorCode={error instanceof ApiError ? error.code : null}
              onRetry={() => void refetch()}
              retrying={isFetching}
              minHeight={160}
            />
          </Card>
        </div>
      </div>
    );
  }

  return (
    <>
      <PageHeader title="连接妙手" />
      <PageContent width="form">
        <motion.div
          variants={reduced ? undefined : fadeUp}
          initial={reduced ? undefined : "hidden"}
          animate={reduced ? undefined : "show"}
          transition={{ duration: 0.18, ease: ease.out }}
          className="w-full"
        >
          <div className="grid gap-4 lg:grid-cols-[1fr_320px]">
            <div className="flex flex-col gap-4">
            <Card padding="normal">
              <CardTitle>账号凭据</CardTitle>

              <div className="mt-4 flex flex-col gap-4">
                {/* 账号名称放在最上面（2026-12-26 负责人：「填了名字和 mcp
                    保存之后名字变成 mcp 了」）。
                    原来这一格叫「备注」，还排在「MCP 密钥」下面，两条都是纯文本
                    输入框 —— 很容易把 MCP 密钥贴进名字里，或者以为名字要在 MCP
                    那里填。现在名字单独一格、在最前、有明确标签，MCP 只留在下面。 */}
                <Field
                  label="账号名称"
                  htmlFor={nameField}
                  error={errors.name ?? null}
                >
                  <Input
                    id={nameField}
                    value={rememberName}
                    maxLength={60}
                    placeholder="不填就用「妙手」+ AppID 末四位"
                    onChange={(event) => {
                      setRememberName(event.currentTarget.value);
                      if (errors.name) setErrors((prev) => ({ ...prev, name: undefined }));
                    }}
                  />
                </Field>

                <Field
                  label="AppID"
                  required
                  htmlFor={appIdField}
                  error={errors.appId ?? null}
                >
                  <Input
                    id={appIdField}
                    value={appId}
                    autoComplete="off"
                    spellCheck={false}
                    invalid={Boolean(errors.appId)}
                    icon={<KeyRound />}
                    onChange={(event) => {
                      setAppId(event.currentTarget.value);
                      if (errors.appId) setErrors((prev) => ({ ...prev, appId: undefined }));
                    }}
                  />
                </Field>

                <Field
                  label="AppSecret"
                  required
                  htmlFor={secretField}
                  error={errors.appSecret ?? null}
                >
                  <Input
                    id={secretField}
                    type="password"
                    value={appSecret}
                    // 密码型输入框上 `autoComplete="off"` 会被 Chrome 忽略，
                    // 浏览器照样把上次存过的密钥填进来，用户看到框里有东西不敢动。
                    // `new-password` 是能被尊重的写法。
                    autoComplete="new-password"
                    spellCheck={false}
                    // 占位符也不留（负责人 2026-11-23：「这个输入框里面怎么还有
                    // 东西」）—— 任何文字都会让人以为框里已经有内容。
                    // 标签「AppSecret」自己就说明了要填什么。
                    invalid={Boolean(errors.appSecret)}
                    onChange={(event) => {
                      setAppSecret(event.currentTarget.value);
                      if (errors.appSecret) setErrors((prev) => ({ ...prev, appSecret: undefined }));
                    }}
                    onKeyDown={(event) => {
                      if (event.key === "Enter") submit();
                    }}
                  />
                </Field>

                <Field label="MCP 密钥">
                  <Input
                    value={mcpKey}
                    autoComplete="off"
                    spellCheck={false}
                    onChange={(event) => setMcpKey(event.currentTarget.value)}
                  />
                </Field>

                {errors.form && <InlineError>{errors.form}</InlineError>}

                <div className="flex items-center gap-2">
                  <Button
                    variant="primary"
                    size="md"
                    loading={connect.isPending}
                    loadingText="正在校验凭据…"
                    icon={<Link2 />}
                    onClick={submit}
                  >
                    连接
                  </Button>
                </div>
              </div>
            </Card>

            </div>

            <div className="flex flex-col gap-4">
              {accounts.length > 0 && (
                <Card padding="normal">
                  <CardTitle className="text-h3">已保存账号</CardTitle>
                  {/* 账号会越攒越多（实测已 15+），列表本身要能滚，
                      否则右侧整块被撑高，左边「连接」按钮跟着被推走。 */}
                  <ul className="mt-3 flex max-h-[420px] flex-col gap-1.5 overflow-y-auto pr-1">
                    {accounts.map((account) => (
                      <li key={account.id}>
                          <div
                            className={cn(
                              "flex w-full items-center gap-1 rounded-md border border-border px-2.5 py-2",
                              "transition-colors duration-fast hover:border-border-strong hover:bg-surface-hover"
                            )}
                          >
                            <button
                              type="button"
                              disabled={connect.isPending}
                              onClick={() => reconnect(account.id)}
                              className="min-w-0 flex-1 text-left disabled:pointer-events-none disabled:opacity-50"
                            >
                              <span className="block truncate text-[13px] font-medium text-fg">
                                {account.name}
                              </span>
                            </button>
                            {mcpBoundIds.includes(account.id) ? (
                              <Badge variant="info" size="sm">MCP</Badge>
                            ) : null}
                            <StatusBadge
                              meta={
                                account.status === "active"
                                  ? { label: "有效", tone: "success", dot: "success" }
                                  : { label: "需重连", tone: "warning", dot: "warning" }
                              }
                            />
                            {/* 改名 / 删除（2026-11-27 负责人：「在连接妙手账号这里
                                加上改名和删除功能」）。
                                这两颗按钮在 <button> 外面 —— 外层整行点击是「重连」，
                                嵌进去会触发重连 + 弹确认框，且 HTML 不允许按钮套按钮。 */}
                            <IconButton
                              size="sm"
                              variant="ghost"
                              label={`编辑 ${account.name}`}
                              title="编辑"
                              icon={<Pencil className="size-3.5" strokeWidth={1.75} />}
                              onClick={() => openEdit(account)}
                            />
                            <IconButton
                              size="sm"
                              variant="ghost"
                              label={`删除 ${account.name}`}
                              title="删除"
                              icon={<Trash2 className="size-3.5 text-danger-600" strokeWidth={1.75} />}
                              onClick={() => setPendingDelete({ id: account.id, name: account.name })}
                            />
                          </div>
                      </li>
                    ))}
                  </ul>
                </Card>
              )}
            </div>
          </div>
        </motion.div>

        {/* 删除账号二次确认。删号不可逆：对方 AppKey 只能由账号主人
            重新生成一次，所以要写清影响，危险操作默认聚焦「取消」。 */}
        <ConfirmDialog
          open={pendingDelete !== null}
          onOpenChange={(next) => !next && setPendingDelete(null)}
          title={`删除「${pendingDelete?.name ?? ""}」？`}
          description="本机保存的 AppID / AppSecret 会被清掉，已采集的商品与已处理结果不受影响。"
          confirmLabel="删除账号"
          danger
          loading={deleteAccount.isPending}
          onConfirm={() => {
            if (!pendingDelete) return;
            // 管理员删全局账号；学员/老师只解绑自己（2026-12-01）。
            // 后端 `/binding` 接口就是为「学员点删除不能 403」加的。
            deleteAccount.mutate(
              { accountId: pendingDelete.id, isAdmin: role === "admin" },
              {
                onSuccess: () => {
                  toast.success(`已删除「${pendingDelete.name}」`);
                  setPendingDelete(null);
                },
                onError: (error) =>
                  toast.error("删除失败", { description: apiErrorMessage(error) }),
              },
            );
          }}
        >
          <p className="text-[13px] leading-5 text-fg-secondary">
            要恢复必须由该妙手账号的主人重新生成 AppKey，并再来这里连接一次。
          </p>
        </ConfirmDialog>

        <Dialog
          open={editTarget !== null}
          onOpenChange={(next) => { if (!next) setEditTarget(null); }}
          title={`编辑账号${editTarget ? `：${editTarget.name}` : ""}`}
          size="sm"
          closeOnOverlay={false}
          footer={(
            <>
              <Button variant="secondary" onClick={() => setEditTarget(null)}>取消</Button>
              <Button
                variant="primary"
                loading={savingEdit}
                loadingText="保存中"
                disabled={!editName.trim()}
                onClick={() => void submitEdit()}
              >
                保存
              </Button>
            </>
          )}
        >
          <div className="space-y-3">
            <Field label="账号名称" htmlFor={editNameField}>
              <Input
                id={editNameField}
                value={editName}
                maxLength={64}
                onChange={(event) => setEditName(event.currentTarget.value)}
              />
            </Field>
            <Field label="MCP 密钥">
              <Input
                value={editMcpKey}
                autoComplete="off"
                spellCheck={false}
                onChange={(event) => setEditMcpKey(event.currentTarget.value)}
              />
            </Field>
          </div>
        </Dialog>
      </PageContent>
    </>
  );
}

export function SoftwareAccountPanel({ redirectTo, onBack, scrollToTop, allowInitialize = false, allowRegister = false, showBack = true }: {
  redirectTo: string;
  onBack: () => void;
  scrollToTop?: () => void;
  allowInitialize?: boolean;
  allowRegister?: boolean;
  showBack?: boolean;
}) {
  const usernameId = useId();
  const passwordId = useId();
  const currentId = useId();
  const nextId = useId();
  const identity = useOperatorIdentity();
  const queryClient = useQueryClient();
  const login = useSoftwareLogin();
  const emailCodeLogin = useEmailCodeLogin();
  const requestEmailCodeLogin = useRequestEmailCodeLogin();
  const register = useSoftwareRegister();
  const requestRegistrationCode = useRequestRegistrationCode();
  const initialize = useInitializeSoftwareCredentials();
  const completePasswordSetup = useCompletePasswordSetup();
  const requestReset = useRequestPasswordReset();
  const confirmReset = useConfirmPasswordReset();
  const [identifier, setIdentifier] = useState(lastLoginIdentifier);
  const [password, setPassword] = useState("");
  const [loginMethod, setLoginMethod] = useState<"password" | "email-code">("password");
  const [loginEmail, setLoginEmail] = useState(lastLoginIdentifier);
  const [rememberIdentifier, setRememberIdentifier] = useState(true);
  const [loginCode, setLoginCode] = useState("");
  const [loginCodeSent, setLoginCodeSent] = useState(false);
  const loginCodeInputRef = useRef<HTMLInputElement>(null);
  const loginEmailInputRef = useRef<HTMLInputElement>(null);
  const identifierInputRef = useRef<HTMLInputElement>(null);
  const passwordInputRef = useRef<HTMLInputElement>(null);
  const [loginFieldErrors, setLoginFieldErrors] = useState<{
    identifier: string | null;
    password: string | null;
  }>({ identifier: null, password: null });
  const [registerName, setRegisterName] = useState("");
  const [registerEmail, setRegisterEmail] = useState("");
  const [registerPassword, setRegisterPassword] = useState("");
  const [registerCode, setRegisterCode] = useState("");
  const [registerCodeSent, setRegisterCodeSent] = useState(false);
  const registerCodeInputRef = useRef<HTMLInputElement>(null);
  const [newPassword, setNewPassword] = useState("");
  const mustChange = identity?.mustChangePassword ?? false;
  const [error, setError] = useState<string | null>(null);
  const [initializing, setInitializing] = useState(false);
  const [registering, setRegistering] = useState(false);
  const [resetting, setResetting] = useState(false);
  const [resetEmail, setResetEmail] = useState("");
  const [resetCode, setResetCode] = useState("");
  const [resetPassword, setResetPassword] = useState("");
  const [resetSent, setResetSent] = useState(false);
  const resetCodeInputRef = useRef<HTMLInputElement>(null);
  const registerCooldown = useEmailCodeCooldown();
  const resetCooldown = useEmailCodeCooldown();
  const loginCooldown = useEmailCodeCooldown();
  const [bootstrapUsername, setBootstrapUsername] = useState("");
  const [bootstrapPassword, setBootstrapPassword] = useState("");
  const navigate = useNavigate();

  useEffect(() => {
    scrollToTop?.();
  }, [initializing, loginCodeSent, loginMethod, mustChange, registering, registerCodeSent, resetting, resetSent, scrollToTop]);

  const submitLogin = () => {
    if (login.isPending) return;
    setError(null);
    const fieldErrors = validateSoftwareLogin(identifier, password);
    setLoginFieldErrors(fieldErrors);
    if (fieldErrors.identifier || fieldErrors.password) {
      if (fieldErrors.identifier) identifierInputRef.current?.focus();
      else passwordInputRef.current?.focus();
      return;
    }
    login.mutate({ identifier: identifier.trim(), password }, {
      onSuccess: (result) => {
        rememberLoginIdentifier(rememberIdentifier ? identifier : null);
        setOperator({ token: result.token, id: result.operator.id, name: result.operator.name, role: result.operator.role, mustChangePassword: result.mustChangePassword });
        setPassword("");
        if (!result.mustChangePassword) {
          void queryClient.invalidateQueries();
          navigate(redirectTo, { replace: true });
        }
      },
      onError: (reason) => setError(apiErrorMessage(reason)),
    });
  };

  const submitEmailCodeRequest = () => {
    if (requestEmailCodeLogin.isPending || loginCooldown.remainingSeconds > 0) return;
    setError(null);
    const email = normalizeEmailForVerification(loginEmail);
    if (!email) {
      setError("请输入有效的邮箱地址");
      return;
    }
    requestEmailCodeLogin.mutate({ email }, {
      onSuccess: () => {
        setLoginCodeSent(true);
        setLoginCode("");
        loginCooldown.startCooldown(EMAIL_CODE_RESEND_COOLDOWN_SECONDS);
        window.requestAnimationFrame(() => loginCodeInputRef.current?.focus());
      },
      onError: (reason) => {
        const retryAfter = retryAfterSecondsFromError(reason);
        if (retryAfter > 0) loginCooldown.startCooldown(retryAfter);
        setError(apiErrorMessage(reason));
      },
    });
  };

  const submitEmailCodeLogin = () => {
    if (emailCodeLogin.isPending) return;
    setError(null);
    const email = normalizeEmailForVerification(loginEmail);
    if (!email) {
      setError("请输入有效的邮箱地址");
      return;
    }
    if (!/^\d{6}$/.test(loginCode.trim())) {
      setError("请输入 6 位邮箱验证码");
      return;
    }
    emailCodeLogin.mutate({ email, code: loginCode.trim() }, {
      onSuccess: (result) => {
        rememberLoginIdentifier(rememberIdentifier ? email : null);
        setOperator({ token: result.token, id: result.operator.id, name: result.operator.name,
          role: result.operator.role, mustChangePassword: result.mustChangePassword });
        setLoginCode("");
        if (!result.mustChangePassword) {
          void queryClient.invalidateQueries();
          navigate(redirectTo, { replace: true });
        }
      },
      onError: (reason) => setError(apiErrorMessage(reason)),
    });
  };

  const submitRegistrationCode = () => {
    if (requestRegistrationCode.isPending || registerCooldown.remainingSeconds > 0) return;
    setError(null);
    const email = normalizeEmailForVerification(registerEmail);
    if (!registerName.trim()) {
      setError("请填写姓名");
      return;
    }
    if (!email) {
      setError("请填写有效的邮箱地址");
      return;
    }
    if (registerPassword.length < 8) {
      setError("密码至少需要 8 个字符");
      return;
    }
    requestRegistrationCode.mutate({ email }, {
      onSuccess: () => {
        setRegisterCodeSent(true);
        setRegisterCode("");
        registerCooldown.startCooldown(EMAIL_CODE_RESEND_COOLDOWN_SECONDS);
        window.requestAnimationFrame(() => registerCodeInputRef.current?.focus());
      },
      onError: (reason) => {
        const retryAfter = retryAfterSecondsFromError(reason);
        if (retryAfter > 0) registerCooldown.startCooldown(retryAfter);
        setError(apiErrorMessage(reason));
      },
    });
  };

  const submitRegister = () => {
    if (register.isPending) return;
    setError(null);
    const email = normalizeEmailForVerification(registerEmail);
    if (!registerName.trim()) {
      setError("请填写姓名");
      return;
    }
    if (!email) {
      setError("请填写有效的邮箱地址");
      return;
    }
    if (registerPassword.length < 8) {
      setError("密码至少需要 8 个字符");
      return;
    }
    if (!/^\d{6}$/.test(registerCode.trim())) {
      setError("请输入 6 位邮箱验证码");
      return;
    }
    register.mutate({ name: registerName.trim(), email, password: registerPassword,
      code: registerCode.trim() }, {
      onSuccess: (result) => {
        setOperator({ token: result.token, id: result.operator.id, name: result.operator.name,
          role: result.operator.role, mustChangePassword: result.mustChangePassword });
        void queryClient.invalidateQueries();
        navigate(redirectTo, { replace: true });
      },
      onError: (reason) => setError(apiErrorMessage(reason)),
    });
  };

  const submitInitialize = () => {
    setError(null);
    if (!bootstrapUsername.trim() || bootstrapPassword.length < 8) {
      setError("请填写用户名，并设置至少 8 个字符的密码");
      return;
    }
    initialize.mutate({ username: bootstrapUsername.trim(), password: bootstrapPassword }, {
      onSuccess: (result) => {
        setOperator({ token: result.token, id: result.operator.id, name: result.operator.name,
          role: result.operator.role, mustChangePassword: result.mustChangePassword });
        void queryClient.invalidateQueries();
        navigate(redirectTo, { replace: true });
      },
      onError: (reason) => setError(apiErrorMessage(reason)),
    });
  };

  const submitPassword = () => {
    if (completePasswordSetup.isPending || !identity || !mustChange) return;
    setError(null);
    if (newPassword.length < 8) {
      setError("新密码至少需要 8 个字符");
      return;
    }
    completePasswordSetup.mutate({ newPassword }, {
      onSuccess: (result) => {
        if (identity) setOperator({ token: result.token, id: identity.id, name: identity.name, role: identity.role, mustChangePassword: result.mustChangePassword });
        void queryClient.invalidateQueries();
        navigate(redirectTo, { replace: true });
      },
      onError: (reason) => setError(apiErrorMessage(reason)),
    });
  };

  const submitResetRequest = () => {
    setError(null);
    const email = normalizeEmailForVerification(resetEmail);
    if (!email) {
      setError("请填写有效的邮箱地址");
      return;
    }
    if (resetCooldown.remainingSeconds > 0) return;
    requestReset.mutate({ email }, {
      onSuccess: () => {
        setResetSent(true);
        setResetCode("");
        resetCooldown.startCooldown(EMAIL_CODE_RESEND_COOLDOWN_SECONDS);
        window.requestAnimationFrame(() => resetCodeInputRef.current?.focus());
      },
      onError: (reason) => {
        const retryAfter = retryAfterSecondsFromError(reason);
        if (retryAfter > 0) resetCooldown.startCooldown(retryAfter);
        setError(apiErrorMessage(reason));
      },
    });
  };

  const submitResetConfirm = () => {
    setError(null);
    const email = normalizeEmailForVerification(resetEmail);
    if (!email) {
      setError("请填写有效的邮箱地址");
      return;
    }
    if (resetPassword.length < 8) {
      setError("新密码至少需要 8 个字符");
      return;
    }
    if (!/^\d{6}$/.test(resetCode.trim())) {
      setError("请输入 6 位邮箱验证码");
      return;
    }
    confirmReset.mutate({ email, code: resetCode.trim(), newPassword: resetPassword }, {
      onSuccess: (result) => {
        setOperator({ token: result.token, id: result.operator.id, name: result.operator.name,
          role: result.operator.role, mustChangePassword: result.mustChangePassword });
        void queryClient.invalidateQueries();
        navigate(redirectTo, { replace: true });
      },
      onError: (reason) => setError(apiErrorMessage(reason)),
    });
  };

  const switchLoginMethod = (method: "password" | "email-code") => {
    setLoginMethod(method);
    setError(null);
    setLoginFieldErrors({ identifier: null, password: null });
    if (method === "email-code" && !loginEmail && identifier.includes("@")) {
      setLoginEmail(identifier.trim());
    }
    window.requestAnimationFrame(() => {
      if (method === "email-code") {
        if (loginCodeSent) loginCodeInputRef.current?.focus();
        else loginEmailInputRef.current?.focus();
      }
      else passwordInputRef.current?.focus();
    });
  };

  return (
    <Card className="w-full rounded-2xl border-border-subtle bg-surface/95 p-6 shadow-3 backdrop-blur-sm sm:p-7" padding="none">
      <CardTitle className="text-[20px] leading-7">
        {resetting ? "找回密码" : allowInitialize && initializing ? "首次设置老师账号" : mustChange ? "设置新密码" : registering ? "创建软件账号" : "登录软件账号"}
      </CardTitle>
      <div className="mt-4 flex flex-col gap-4">
        {resetting ? <>
          <p className="text-[13px] leading-5 text-fg-secondary">通过绑定邮箱接收一次性验证码，验证码 15 分钟内有效。</p>
          <Field label="绑定邮箱" required htmlFor={usernameId}><Input id={usernameId} type="email" autoComplete="email" value={resetEmail} disabled={requestReset.isPending} onChange={(e) => { setResetEmail(e.currentTarget.value); setResetSent(false); setResetCode(""); resetCooldown.startCooldown(0); }} onKeyDown={(e) => { if (e.key === "Enter") submitResetRequest(); }} /></Field>
          {resetSent && <p role="status" className="text-[13px] leading-5 text-fg-secondary">如果该邮箱对应有效账号，系统会尝试发送验证码。请检查收件箱和垃圾邮件；暂未收到时可以重新发送。</p>}
          {!resetSent ? <Button loading={requestReset.isPending} disabled={resetCooldown.remainingSeconds > 0} onClick={submitResetRequest}>{resetCooldown.remainingSeconds > 0 ? `等待 ${resetCooldown.remainingSeconds} 秒后重发` : "发送验证码"}</Button> : <>
            <Field label="邮箱验证码" required htmlFor={passwordId}><Input ref={resetCodeInputRef} id={passwordId} autoComplete="one-time-code" inputMode="numeric" maxLength={6} value={resetCode} onChange={(e) => setResetCode(e.currentTarget.value.replace(/\D/g, "").slice(0, 6))} onKeyDown={(e) => { if (e.key === "Enter") submitResetConfirm(); }} /></Field>
            <Field label="新密码" required htmlFor={nextId}><Input id={nextId} type="password" autoComplete="new-password" value={resetPassword} onChange={(e) => setResetPassword(e.currentTarget.value)} onKeyDown={(e) => { if (e.key === "Enter") submitResetConfirm(); }} /></Field>
            <div className="flex flex-wrap gap-2"><Button loading={confirmReset.isPending} onClick={submitResetConfirm}>重置密码并登录</Button><Button size="sm" variant="ghost" loading={requestReset.isPending} disabled={resetCooldown.remainingSeconds > 0} onClick={submitResetRequest}>{resetCooldown.remainingSeconds > 0 ? `重新发送（${resetCooldown.remainingSeconds} 秒）` : "重新发送验证码"}</Button></div>
          </>}
          <Button variant="ghost" onClick={() => { setResetting(false); setResetSent(false); setError(null); }}>返回登录</Button>
        </> : allowInitialize && initializing ? <>
          <p className="text-[13px] leading-5 text-fg-secondary">首次接管仅可设置一次。完成后本机令牌失效，后续请使用老师账号登录。</p>
          <Field label="老师用户名" required htmlFor={usernameId}><Input id={usernameId} autoComplete="username" value={bootstrapUsername} onChange={(e) => setBootstrapUsername(e.currentTarget.value)} /></Field>
          <Field label="登录密码" required htmlFor={passwordId}><Input id={passwordId} type="password" autoComplete="new-password" value={bootstrapPassword} onChange={(e) => setBootstrapPassword(e.currentTarget.value)} /></Field>
          <div className="flex flex-wrap gap-2"><Button loading={initialize.isPending} onClick={submitInitialize}>完成首次接管</Button><Button variant="ghost" onClick={() => setInitializing(false)}>返回登录</Button></div>
        </> : mustChange ? <>
          <p className="text-[13px] leading-5 text-fg-secondary">首次登录需要先修改初始密码。</p>
          <Field label="新密码" required htmlFor={nextId}><Input id={nextId} type="password" autoComplete="new-password" value={newPassword} onChange={(e) => setNewPassword(e.currentTarget.value)} /></Field>
          <Button loading={completePasswordSetup.isPending} onClick={submitPassword}>保存新密码</Button>
        </> : registering ? <>
          <p className="text-[13px] leading-5 text-fg-secondary">验证码 15 分钟内有效。注册成功后会自动登录；登录后可在“连接妙手”中绑定妙手账号。</p>
          <Field label="姓名" required htmlFor={usernameId}><Input id={usernameId} autoComplete="name" value={registerName} onChange={(e) => setRegisterName(e.currentTarget.value)} /></Field>
          <Field label="邮箱" required htmlFor={currentId}><Input id={currentId} type="email" autoComplete="email" value={registerEmail} disabled={requestRegistrationCode.isPending || registerCodeSent} onChange={(e) => { setRegisterEmail(e.currentTarget.value); setRegisterCodeSent(false); setRegisterCode(""); registerCooldown.startCooldown(0); }} onKeyDown={(e) => { if (e.key === "Enter" && !registerCodeSent) submitRegistrationCode(); }} /></Field>
          {registerCodeSent && <Button size="sm" variant="ghost" disabled={register.isPending || requestRegistrationCode.isPending} onClick={() => { setRegisterCodeSent(false); setRegisterCode(""); setError(null); }}>修改邮箱</Button>}
          <Field label="设置密码" required htmlFor={passwordId}><Input id={passwordId} type="password" autoComplete="new-password" value={registerPassword} onChange={(e) => setRegisterPassword(e.currentTarget.value)} onKeyDown={(e) => { if (e.key === "Enter") submitRegister(); }} /></Field>
          {registerCodeSent && <>
            <p role="status" className="text-[13px] leading-5 text-fg-secondary">
              验证码已发送至 {normalizeEmailForVerification(registerEmail)}，15 分钟内有效。请检查收件箱和垃圾邮件；重新发送会使之前的验证码失效。
            </p>
            <Field label="邮箱验证码" required htmlFor={nextId}><Input ref={registerCodeInputRef} id={nextId} autoComplete="one-time-code" inputMode="numeric" maxLength={6} value={registerCode} onChange={(e) => setRegisterCode(e.currentTarget.value.replace(/\D/g, "").slice(0, 6))} onKeyDown={(e) => { if (e.key === "Enter") submitRegister(); }} /></Field>
          </>}
          {!registerCodeSent ? <Button block size="lg" loading={requestRegistrationCode.isPending} disabled={registerCooldown.remainingSeconds > 0} onClick={submitRegistrationCode}>{registerCooldown.remainingSeconds > 0 ? `等待 ${registerCooldown.remainingSeconds} 秒后重发` : "发送验证码"}</Button> : <div className="flex flex-wrap gap-2"><Button block size="lg" loading={register.isPending} onClick={submitRegister}>完成注册并登录</Button><Button size="sm" variant="ghost" loading={requestRegistrationCode.isPending} disabled={registerCooldown.remainingSeconds > 0} onClick={submitRegistrationCode}>{registerCooldown.remainingSeconds > 0 ? `重新发送（${registerCooldown.remainingSeconds} 秒）` : "重新发送验证码"}</Button></div>}
          <Button size="sm" variant="ghost" onClick={() => { setRegistering(false); setError(null); }}>已有账号，返回登录</Button>
        </> : <>
          {loginMethod === "email-code" ? <>
            <p className="text-[13px] leading-5 text-fg-secondary">使用已验证邮箱接收一次性验证码登录。</p>
            <Field
              label="邮箱"
              required
              htmlFor={currentId}
              action={
                <Button size="sm" variant="ghost" className="-my-1 shrink-0 px-1 text-brand-700 hover:bg-transparent hover:text-brand-800"
                  disabled={requestEmailCodeLogin.isPending || emailCodeLogin.isPending} onClick={() => switchLoginMethod("password")}>
                  密码登录
                </Button>
              }
            >
              <Input
                ref={loginEmailInputRef}
                id={currentId}
                type="email"
                autoComplete="email"
                value={loginEmail}
                disabled={requestEmailCodeLogin.isPending || emailCodeLogin.isPending}
                onChange={(event) => {
                  setLoginEmail(event.currentTarget.value);
                  setLoginCodeSent(false);
                  setLoginCode("");
                  loginCooldown.startCooldown(0);
                  setError(null);
                }}
                onKeyDown={(event) => {
                  if (event.key === "Enter" && !loginCodeSent) submitEmailCodeRequest();
                }}
              />
            </Field>
            {!loginCodeSent ? (
              <Button block size="lg" loading={requestEmailCodeLogin.isPending}
                disabled={loginCooldown.remainingSeconds > 0} onClick={submitEmailCodeRequest}>
                {loginCooldown.remainingSeconds > 0
                  ? `等待 ${loginCooldown.remainingSeconds} 秒后重发`
                  : "发送登录验证码"}
              </Button>
            ) : <>
              <p role="status" className="text-[13px] leading-5 text-fg-secondary">
                如果该邮箱已验证并绑定账号，验证码会发送到邮箱。请检查收件箱和垃圾邮件，验证码 15 分钟内有效。
              </p>
              <Field label="邮箱验证码" required htmlFor={nextId}>
                <Input
                  id={nextId}
                  ref={loginCodeInputRef}
                  autoComplete="one-time-code"
                  inputMode="numeric"
                  maxLength={6}
                  value={loginCode}
                  onChange={(event) => setLoginCode(event.currentTarget.value.replace(/\D/g, "").slice(0, 6))}
                  onKeyDown={(event) => { if (event.key === "Enter") submitEmailCodeLogin(); }}
                />
              </Field>
              <div className="flex flex-col gap-2">
                <Button block size="lg" loading={emailCodeLogin.isPending} onClick={submitEmailCodeLogin}>
                  验证并登录
                </Button>
                <Button size="sm" variant="ghost" loading={requestEmailCodeLogin.isPending}
                  disabled={loginCooldown.remainingSeconds > 0} onClick={submitEmailCodeRequest}>
                  {loginCooldown.remainingSeconds > 0
                    ? `重新发送（${loginCooldown.remainingSeconds} 秒）`
                    : "重新发送验证码"}
                </Button>
              </div>
            </>}
          </> : <>
          <Field label="邮箱或用户名" required htmlFor={usernameId} error={loginFieldErrors.identifier}><Input ref={identifierInputRef} id={usernameId} autoComplete="username" value={identifier} invalid={Boolean(loginFieldErrors.identifier)} onChange={(e) => { setIdentifier(e.currentTarget.value); setLoginFieldErrors((current) => ({ ...current, identifier: null })); }} onKeyDown={(e) => { if (e.key === "Enter") submitLogin(); }} /></Field>
          <Field
            label="密码"
            required
            htmlFor={passwordId}
            error={loginFieldErrors.password}
            action={
              <Button size="sm" variant="ghost" className="-my-1 shrink-0 px-1 text-brand-700 hover:bg-transparent hover:text-brand-800"
                disabled={login.isPending} onClick={() => switchLoginMethod("email-code")}>
                验证码登录
              </Button>
            }
          >
            <div className="relative flex items-center">
              <Input ref={passwordInputRef} id={passwordId} type="password" autoComplete="current-password" value={password} invalid={Boolean(loginFieldErrors.password)} onChange={(e) => { setPassword(e.currentTarget.value); setLoginFieldErrors((current) => ({ ...current, password: null })); }} onKeyDown={(e) => { if (e.key === "Enter") submitLogin(); }} />
            </div>
          </Field>
          <div className="flex items-center justify-between gap-3">
            <Checkbox
              checked={rememberIdentifier}
              onChange={(checked) => {
                setRememberIdentifier(checked);
                if (!checked) rememberLoginIdentifier(null);
              }}
              label="记住账号"
            />
            <span className="text-xs text-fg-muted">仅保存账号名，不保存密码</span>
          </div>
          <div className="flex flex-col gap-1">
            <Button block size="lg" loading={login.isPending} iconRight={<ArrowRight className="size-4" />} onClick={submitLogin}>登录</Button>
          </div>
          </>}
          <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border-subtle pt-2">
            {showBack && !allowInitialize && <Button size="sm" variant="ghost" onClick={onBack}>返回妙手绑定</Button>}
            <Button size="sm" variant="ghost" onClick={() => { setResetting(true); setError(null); }}>忘记密码</Button>
            {allowRegister && <Button size="sm" variant="ghost" onClick={() => { setRegistering(true); setError(null); }}>创建新账号</Button>}
          </div>
          {allowInitialize && <Button variant="ghost" onClick={() => setInitializing(true)}>首次设置老师账号</Button>}
        </>}
        {error && <InlineError>{error}</InlineError>}
      </div>
    </Card>
  );
}

export default UnlockPage;
