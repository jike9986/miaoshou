// design-system §5.11 Toaster 挂载点 · §7.1 主框架 · §8.1 路由骨架
// 业务路由：/automation /warehouse /schedules /words /unlock，另有 /settings（操作员与审计日志）。
// 与老版一致，采集箱和图片翻译没有独立页面。
// 未连接妙手时自动跳 /unlock（features/auth/guard），用户选择「稍后连接」后不再强跳。

import { Navigate, Outlet, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { useEffect, useRef, useState, type ReactNode } from "react";
import {
  CalendarClock,
  KeyRound,
  PackageSearch,
  ShoppingCart,
  Zap,
} from "lucide-react";
import { AppShell, BrandMark } from "@/components/layout/AppShell";
import { ErrorBoundary } from "@/components/layout/ErrorBoundary";
import type { SidebarNavGroup } from "@/components/layout/Sidebar";
import { PageContent, PageHeader } from "@/components/layout/PageHeader";
import { AppToaster, toast } from "@/components/ui/toast";
import { EmptyState } from "@/components/ui/empty-state";
import { UnlockPage } from "@/features/auth/UnlockPage";
import { LoginPage } from "@/features/auth/LoginPage";
import { WarehousePage } from "@/features/warehouse/WarehousePage";
import { ProductDetailPage } from "@/features/warehouse/ProductDetailPage";
import { AutomationPage } from "@/features/automation/AutomationPage";
import { SchedulesPage } from "@/features/schedules/SchedulesPage";
import { PurchasePage } from "@/features/purchase/PurchasePage";
import { SettingsPage } from "@/features/settings/SettingsPage";
import { useAuthStatus, useVersion } from "@/lib/queries";
import { useOperatorSession } from "@/features/auth/guard";
import { hasRuntimeToken } from "@/lib/bootstrap";
import { api, resolveApiBase } from "@/lib/api";
import { shouldShowLocalTokenNotice } from "@/lib/apiTarget";
import { clearOperator, operatorDisplayName, refreshOperatorProfile, useOperatorIdentity } from "@/lib/operator";
import { clearOperatorQueryClients } from "@/lib/operatorQueryClientRegistry.mjs";
import { resetOperatorSessionUiState } from "@/features/stores";
import { SHOW_ACCOUNT_UI } from "@/lib/featureFlags";
import { Button } from "@/components/ui/button";
import { UpdateDialog } from "@/components/layout/UpdateDialog";

/* ------------------------------------------------------------------ *
 * 左侧导航（与路由一一对应）
 * ------------------------------------------------------------------ */

const NAV_ALL: SidebarNavGroup[] = [
  {
    title: "功能",
    items: [
      { to: "/automation", label: "自动化上品", icon: Zap },
      { to: "/purchase", label: "采购", icon: ShoppingCart },
      { to: "/warehouse", label: "成品仓库", icon: PackageSearch },
      { to: "/schedules", label: "定时发布", icon: CalendarClock },
      { to: "/unlock", label: "连接妙手", icon: KeyRound },
    ],
  },
];

/** 学员只看成品仓库 / 定时发布 / 连接妙手；不显示也不能访问自动化与违规词库 */
const NAV_MEMBER: SidebarNavGroup[] = [
  {
    title: "功能",
    items: [
      { to: "/automation", label: "自动化上品", icon: Zap },
      { to: "/purchase", label: "采购", icon: ShoppingCart },
      { to: "/warehouse", label: "成品仓库", icon: PackageSearch },
      { to: "/schedules", label: "定时发布", icon: CalendarClock },
      { to: "/unlock", label: "连接妙手", icon: KeyRound },
    ],
  },
];

// 标题栏中部不再显示面包屑（老版顶部只有 logo + 右侧账号与开始处理），
// 页面标题交给各自 PageHeader。这里保留表结构仅供将来需要时启用。

/* ------------------------------------------------------------------ *
 * 壳：账号区 + 顶部店铺下拉 + 自动跳转
 * ------------------------------------------------------------------ */

function Shell() {
  const navigate = useNavigate();
  const location = useLocation();
  const operatorIdentity = useOperatorIdentity();
  const [currentShortId, setCurrentShortId] = useState<string | null>(null);
  // 单机模式：不再等「有人登录」才查状态 —— 本机令牌就能查，否则未登录时
  // 侧栏永远显示「妙手未连接」、版本检查也不跑。
  // status 不再用（底部不显示连接状态了），但缓存还是要保持热 ——
  // 其他页面依赖同一个 queryKey。
  useAuthStatus(true);
  const versionQuery = useVersion(true, hasRuntimeToken() || Boolean(operatorIdentity?.token));
  const notifiedVersion = useRef<string | null>(null);
  // 角色可能被管理员在别处改过（学员 → 老师），而本地只存了登录那一刻的值。
  // 每次启动都用后端的最新身份校正一次，否则被提权的人界面还是学员：
  // 看不到「自动化结果」「改重量尺寸」，还会继续调学员专属的
  // /warehouse/reconcile-claims 拿 403。
  useEffect(() => {
    if (!operatorIdentity?.token) return;
    let alive = true;
    void api
      .get<{ current?: { name?: string; role?: "admin" | "teacher" | "member"; shortId?: string } }>("/operators")
      .then((data) => {
        if (!alive || !data?.current) return;
        refreshOperatorProfile({ name: data.current.name, role: data.current.role });
        if (data.current.shortId) setCurrentShortId(data.current.shortId);
      })
      .catch(() => {});
    return () => { alive = false; };
  }, [operatorIdentity?.token]);

  useEffect(() => {
    const version = versionQuery.data;
    if (!version?.ok || !version.updateAvailable || !version.latest
      || notifiedVersion.current === version.latest) return;
    notifiedVersion.current = version.latest;
    // 仅作为备选：弹窗已经在 UpdateDialog 里自动出现；这里的 toast 保底，
    // 万一弹窗被关掉后用户还记得有更新，可以从设置里二次触发。
  }, [versionQuery.data]);

  useEffect(() => {
    if (operatorIdentity?.mustChangePassword && location.pathname !== "/login") {
      navigate("/login", { replace: true, state: { from: location.pathname } });
    }
  }, [operatorIdentity?.mustChangePassword, location.pathname, navigate]);

  // 操作员名：已设置显示名字，未设置标注「本机（未设置）」——
  // 多人共用一台机器时，左下角随时能看到「现在是谁在操作」。
  //
  // 2026-11-24 负责人：「软件最下角不要显示妙手已连接，只需要显示图像、
  // 名字和数字 id，数字 id 可以加个椭圆底，让数字明显一点，数字前面不要
  // 这个 # 就纯六位数字，老师学员也不要显示」。
  // 所以 detail 只剩数字 ID（纯 6 位，无 #），角色和连接状态都不再出现。
  const operatorLabel = operatorIdentity
    ? operatorDisplayName()
    : `${operatorDisplayName()}（未设置）`;
  const operatorShortId = currentShortId ?? null;

  const logout = (): void => {
    clearOperatorQueryClients();
    resetOperatorSessionUiState();
    if (!clearOperator()) {
      toast.error("登录记录清理失败", {
        description: "当前已退出，请检查电脑存储权限。下次启动时请确认账号身份。",
        duration: 10000,
      });
    }
    navigate("/login", { replace: true });
  };

  const isMember = operatorIdentity?.role === "member";
  const nav = isMember ? NAV_MEMBER : NAV_ALL;

  return (
    <>
      <TokenNotice />
      <AppShell
        nav={nav}
        brand={{ icon: <BrandMark className="size-4" />, name: "奥皇上品" }}
        account={SHOW_ACCOUNT_UI ? {
          name: operatorLabel,
          shortId: operatorShortId,
        } : null}
        onAccountClick={SHOW_ACCOUNT_UI ? () => navigate("/settings") : undefined}
        onAccountLogout={SHOW_ACCOUNT_UI ? logout : undefined}
        onSettingsClick={() => navigate("/settings")}
        // 标题栏不再放账号/店铺切换：账号和店铺已经挪到「开始处理」旁边，
        // 这里再放一份就是两套重复控件，只会占掉标题栏高度。
        // 也不传 routeMeta：标题栏中部不显示「功能 / 板块名」面包屑。
        // 老版顶部只有 logo，页面标题由 PageHeader 负责。
      />
      {/* 自动更新弹窗：检测到新版本时自动弹出，软件内下载+重启安装 */}
      <UpdateDialog
        version={versionQuery.data}
        onViewSettings={() => navigate("/settings?tab=about")}
      />
    </>
  );
}

function RequireSoftwareLogin() {
  const identity = useOperatorIdentity();
  const location = useLocation();
  if (!SHOW_ACCOUNT_UI || identity) return <Outlet />;
  return <Navigate to="/login" replace state={{ from: location.pathname }} />;
}


function WorkspaceHome() {
  const identity = useOperatorIdentity();
  return <Navigate to={identity?.role === "member" ? "/warehouse" : "/automation"} replace />;
}

/** Validate the persisted token before rendering routes that can issue business requests. */
function OperatorSessionGate({ children }: { children: ReactNode }) {
  const identity = useOperatorIdentity();
  const session = useOperatorSession(identity?.token ?? null);
  const navigate = useNavigate();

  if (!identity) return <>{children}</>;
  if (session.isPending) {
    return (
      <main className="grid min-h-screen place-items-center bg-canvas px-6 text-fg">
        <p role="status" className="text-[14px] text-fg-secondary">正在验证登录状态…</p>
      </main>
    );
  }
  if (session.isError) {
    return (
      <main className="grid min-h-screen place-items-center bg-canvas px-6 text-fg">
        <section className="flex max-w-sm flex-col items-center gap-3 text-center" role="alert">
          <p className="text-[15px] font-semibold">暂时无法验证登录状态</p>
          <p className="text-[13px] leading-5 text-fg-secondary">请检查网络连接后重试。</p>
          <Button loading={session.isFetching} onClick={() => void session.refetch()}>重新验证</Button>
          <Button variant="ghost" onClick={() => {
            clearOperator();
            navigate("/login", { replace: true });
          }}>退出当前账号并返回登录</Button>
        </section>
      </main>
    );
  }
  return <>{children}</>;
}

/* ------------------------------------------------------------------ *
 * 404 / 令牌缺失
 * ------------------------------------------------------------------ */

function NotFoundPage() {
  const navigate = useNavigate();
  return (
    <>
      <PageHeader title="页面不存在" />
      <PageContent width="form">
        <EmptyState
          title="没有找到这个页面"
          description="地址可能已变更，请从左侧导航重新进入。"
          action={{ label: "返回仓库", onClick: () => navigate("/warehouse", { replace: true }) }}
          minHeight={320}
        />
      </PageContent>
    </>
  );
}

/** 本机初始化缺少令牌时提示；远端服务使用软件账号会话。 */
function TokenNotice() {
  const identity = useOperatorIdentity();
  if (!shouldShowLocalTokenNotice({
    apiBase: resolveApiBase(),
    hasRuntimeToken: hasRuntimeToken(),
    hasSoftwareSession: Boolean(identity?.token),
  })) return null;
  return (
    <div className="fixed inset-x-0 top-0 z-[70] border-b border-warning-600/20 bg-warning-50 px-6 py-2 text-center text-[13px] leading-5 text-warning-700">
      未拿到本地访问令牌：桌面端由 Electron 注入；浏览器预览请确认后端已在 8812 端口启动后刷新页面。
    </div>
  );
}

export default function App() {
  return (
    <>
      {/* 顶层兜底：连路由骨架本身抛错也不许白屏。页面级兜底在 AppShell 里，
          这一层管 Shell/Sidebar 之类的外壳。 */}
      <ErrorBoundary title="界面没能启动">
        <OperatorSessionGate>
          <Routes>
            <Route path="/login" element={<LoginPage />} />
            <Route path="/" element={<Shell />}>
              <Route index element={<WorkspaceHome />} />
              <Route element={<RequireSoftwareLogin />}>
                <Route path="unlock" element={<UnlockPage />} />
                <Route path="automation" element={<AutomationPage />} />
                <Route path="warehouse" element={<WarehousePage />} />
                <Route path="warehouse/:ident" element={<ProductDetailPage />} />
                <Route path="schedules" element={<SchedulesPage />} />
                <Route path="purchase" element={<PurchasePage />} />
                <Route path="settings" element={<SettingsPage />} />
                <Route path="collect" element={<Navigate to="/automation" replace />} />
                <Route path="collect-box" element={<Navigate to="/automation" replace />} />
                <Route path="images" element={<Navigate to="/automation" replace />} />
                <Route path="carrier" element={<Navigate to="/warehouse" replace />} />
                <Route path="publish" element={<Navigate to="/schedules" replace />} />
                <Route path="words" element={<Navigate to="/settings?tab=words" replace />} />
                <Route path="words/*" element={<Navigate to="/settings?tab=words" replace />} />
              </Route>
              <Route path="*" element={<NotFoundPage />} />
            </Route>
          </Routes>
        </OperatorSessionGate>
      </ErrorBoundary>
      <AppToaster position="bottom-right" />
    </>
  );
}
