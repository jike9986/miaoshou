// 妙手 MCP 面板（2026-12-23）
//
// 妙手 2026-12 开放的 MCP 通道：`https://j.erp.91miaoshou.com/mcp`，
// 认证头 `X-Mcp-Key`（与当前登录的妙手子账号绑定，不是开放平台的 app_key/app_secret）。
//
// 这里只做「配密钥 → 看工具 → 调工具」：
//   · 上品链路（采集→草稿→发布）已经有 OpenAPI 版本 + 幂等/回执状态机，
//     不换成 MCP；
//   · MCP 补的是我们原来没有的能力：销量/周转/利润/订单/库存查询、AI 文案与图片。
import { useCallback, useEffect, useMemo, useState } from "react";
import { Plug, RefreshCw, Search, Trash2 } from "lucide-react";
import { Button, Card, CardDescription, CardTitle, Input, toast } from "@/components/ui";
import { api, apiErrorMessage } from "@/lib/api";
import { useAuthStatus } from "@/lib/queries";

interface McpStatus {
  accountId: string;
  configured: boolean;
  hint: string;
  url: string;
}

interface McpTool {
  name: string;
  description?: string;
  inputSchema?: Record<string, unknown>;
}

interface McpToolsResponse {
  accountId: string;
  total: number;
  tools: McpTool[];
}

export function McpPanel() {
  const statusQuery = useAuthStatus();
  const accountId = statusQuery.data?.accountId ?? null;
  const [status, setStatus] = useState<McpStatus | null>(null);
  const [keyInput, setKeyInput] = useState("");
  const [saving, setSaving] = useState(false);
  const [tools, setTools] = useState<McpTool[]>([]);
  const [loadingTools, setLoadingTools] = useState(false);
  const [keyword, setKeyword] = useState("");
  const [selected, setSelected] = useState<McpTool | null>(null);
  const [argsText, setArgsText] = useState("{}");
  const [calling, setCalling] = useState(false);
  const [resultText, setResultText] = useState("");

  const loadStatus = useCallback(async (): Promise<void> => {
    if (!accountId) return;
    try {
      const data = await api.get<McpStatus>("/mcp/status", { query: { accountId } });
      setStatus(data);
    } catch (error) {
      toast.error("读取 MCP 状态失败", { description: apiErrorMessage(error) });
    }
  }, [accountId]);

  useEffect(() => { void loadStatus(); }, [loadStatus]);

  const loadTools = useCallback(async (refresh = false): Promise<void> => {
    if (!accountId) return;
    setLoadingTools(true);
    try {
      const data = await api.get<McpToolsResponse>("/mcp/tools", {
        query: { accountId, refresh: refresh ? true : undefined },
        timeoutMs: 60_000,
      });
      setTools(data.tools);
    } catch (error) {
      toast.error("读取 MCP 工具列表失败", { description: apiErrorMessage(error) });
    } finally {
      setLoadingTools(false);
    }
  }, [accountId]);

  const saveKey = async (): Promise<void> => {
    if (!accountId || !keyInput.trim()) return;
    setSaving(true);
    try {
      const data = await api.post<{ hint: string; toolCount: number }, { accountId: string; key: string }>(
        "/mcp/key", { accountId, key: keyInput.trim() }, { timeoutMs: 60_000 });
      toast.success("MCP 密钥已保存", { description: `连接成功，共 ${data.toolCount} 个工具` });
      setKeyInput("");
      await loadStatus();
      await loadTools(true);
    } catch (error) {
      toast.error("MCP 密钥校验失败", { description: apiErrorMessage(error) });
    } finally {
      setSaving(false);
    }
  };

  const removeKey = async (): Promise<void> => {
    if (!accountId) return;
    try {
      await api.del(`/mcp/key?accountId=${encodeURIComponent(accountId)}`);
      toast.success("MCP 密钥已删除");
      setTools([]);
      setSelected(null);
      await loadStatus();
    } catch (error) {
      toast.error("删除失败", { description: apiErrorMessage(error) });
    }
  };

  const callTool = async (): Promise<void> => {
    if (!accountId || !selected) return;
    let args: Record<string, unknown>;
    try {
      args = JSON.parse(argsText || "{}") as Record<string, unknown>;
    } catch {
      toast.error("参数不是合法 JSON");
      return;
    }
    setCalling(true);
    setResultText("");
    try {
      const data = await api.post<{ result: unknown }, { accountId: string; name: string; arguments: Record<string, unknown> }>(
        "/mcp/call", { accountId, name: selected.name, arguments: args }, { timeoutMs: 120_000 });
      setResultText(JSON.stringify(data.result, null, 2));
    } catch (error) {
      setResultText(`调用失败：${apiErrorMessage(error)}`);
    } finally {
      setCalling(false);
    }
  };

  const filtered = useMemo(() => {
    const text = keyword.trim().toLowerCase();
    if (!text) return tools;
    return tools.filter((tool) =>
      tool.name.toLowerCase().includes(text)
      || String(tool.description || "").toLowerCase().includes(text));
  }, [tools, keyword]);

  return (
    <div className="space-y-4">
      <Card padding="normal">
        <div className="flex items-center gap-2">
          <Plug className="size-4 text-fg-muted" strokeWidth={1.75} />
          <CardTitle>妙手 MCP</CardTitle>
        </div>
        <CardDescription>
          妙手 2026-12 开放的 MCP 通道（Streamable HTTP）。密钥在妙手后台
          「更多 → MCP 管理」里复制，与当前登录的妙手子账号绑定。
        </CardDescription>
        <div className="mt-4 space-y-3 border-t border-border pt-4">
          <div className="text-sm text-fg-secondary">
            状态：
            {status?.configured
              ? <span className="text-success-700">已配置（末 4 位 {status.hint}）</span>
              : <span className="text-warning-700">未配置</span>}
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <Input
              className="min-w-[280px] flex-1"
              placeholder="粘贴 X-Mcp-Key（mcp_…）"
              value={keyInput}
              onChange={(event) => setKeyInput(event.target.value)}
            />
            <Button loading={saving} loadingText="校验中" onClick={() => void saveKey()}>
              保存并测试
            </Button>
            {status?.configured ? (
              <Button variant="secondary" onClick={() => void removeKey()}>
                <Trash2 className="size-3.5" /> 删除
              </Button>
            ) : null}
          </div>
        </div>
      </Card>

      <Card padding="normal">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <CardTitle>工具（{tools.length}）</CardTitle>
          <div className="flex items-center gap-2">
            <div className="relative">
              <Search className="pointer-events-none absolute left-2 top-1/2 size-3.5 -translate-y-1/2 text-fg-muted" />
              <Input
                className="w-[240px] pl-7"
                placeholder="搜索工具名 / 描述"
                value={keyword}
                onChange={(event) => setKeyword(event.target.value)}
              />
            </div>
            <Button
              variant="secondary"
              loading={loadingTools}
              loadingText="加载中"
              onClick={() => void loadTools(true)}
            >
              <RefreshCw className="size-3.5" /> 刷新
            </Button>
          </div>
        </div>
        <div className="mt-3 max-h-[320px] overflow-auto rounded-md border border-border">
          {filtered.length === 0 ? (
            <div className="p-4 text-sm text-fg-muted">
              {status?.configured ? "没有匹配的工具" : "先配置 MCP 密钥"}
            </div>
          ) : filtered.map((tool) => (
            <button
              key={tool.name}
              type="button"
              className={`block w-full border-b border-border px-3 py-2 text-left text-sm hover:bg-canvas-inset ${
                selected?.name === tool.name ? "bg-canvas-inset" : ""
              }`}
              onClick={() => {
                setSelected(tool);
                setArgsText("{}");
                setResultText("");
              }}
            >
              <div className="font-mono text-xs text-fg-primary">{tool.name}</div>
              {tool.description ? (
                <div className="mt-0.5 line-clamp-2 text-xs text-fg-muted">{tool.description}</div>
              ) : null}
            </button>
          ))}
        </div>
      </Card>

      {selected ? (
        <Card padding="normal">
          <CardTitle>调用：{selected.name}</CardTitle>
          <CardDescription>参数按工具的 inputSchema 填 JSON。</CardDescription>
          <textarea
            className="mt-3 h-32 w-full rounded-md border border-border bg-surface-1 p-2 font-mono text-xs"
            value={argsText}
            onChange={(event) => setArgsText(event.target.value)}
          />
          <div className="mt-2">
            <Button loading={calling} loadingText="调用中" onClick={() => void callTool()}>
              调用
            </Button>
          </div>
          {resultText ? (
            <pre className="mt-3 max-h-[320px] overflow-auto rounded-md border border-border bg-surface-1 p-2 text-xs">
              {resultText}
            </pre>
          ) : null}
        </Card>
      ) : null}
    </div>
  );
}
