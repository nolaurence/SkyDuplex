import React, { useEffect, useState } from "react";
import {
  Alert,
  Button,
  Card,
  Col,
  Divider,
  Flex,
  Input,
  Row,
  Segmented,
  Space,
  Tag,
  Typography,
} from "antd";
import {
  ApiOutlined,
  DeleteOutlined,
  ExportOutlined,
  PlusOutlined,
  ReloadOutlined,
  SafetyCertificateOutlined,
  SearchOutlined,
} from "@ant-design/icons";
import type {
  DiagnosticsBusSnapshot,
  DiagnosticsMetricsSnapshot,
  DiagnosticsRunEntry,
  ToolBridgeSnapshot,
} from "../../shared/protocol";
import type { SidecarClient } from "../sidecar/client";

const { Text } = Typography;

interface DiagnosticsPanelProps {
  client: SidecarClient;
}

export function DiagnosticsPanel({ client }: DiagnosticsPanelProps) {
  const [metrics, setMetrics] = useState<DiagnosticsMetricsSnapshot | null>(null);
  const [bus, setBus] = useState<DiagnosticsBusSnapshot | null>(null);
  const [bridge, setBridge] = useState<ToolBridgeSnapshot | null>(null);
  const [grants, setGrants] = useState<string[]>([]);
  const [runs, setRuns] = useState<DiagnosticsRunEntry[]>([]);
  const [replayBusyId, setReplayBusyId] = useState<string | null>(null);
  const [replayNotice, setReplayNotice] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [memQuery, setMemQuery] = useState("");
  const [memResults, setMemResults] = useState<
    Array<{ source: string; title: string; text: string; score: number }>
  >([]);
  const [memStats, setMemStats] = useState<{
    turns: number;
    summaries: number;
    receipts: number;
  } | null>(null);

  const [mcpTransport, setMcpTransport] = useState<"stdio" | "http">("stdio");
  const [mcpName, setMcpName] = useState("");
  const [mcpCommand, setMcpCommand] = useState("");
  const [mcpArgs, setMcpArgs] = useState("");
  const [mcpUrl, setMcpUrl] = useState("");
  const [mcpSaving, setMcpSaving] = useState(false);
  const [mcpProbing, setMcpProbing] = useState<string | null>(null);
  const [mcpToolsPreview, setMcpToolsPreview] = useState<Record<string, string[]>>({});

  const refreshAll = async () => {
    setLoading(true);
    setError(null);
    try {
      const [m, b, t, g, r] = await Promise.all([
        client.getDiagnosticsMetrics(20),
        client.getDiagnosticsBus(25),
        client.getToolBridgeStatus(),
        client.getSafetyGrants(),
        client.getDiagnosticsRuns(8).catch(() => ({ runsRoot: "", runs: [] })),
      ]);
      setMetrics(m);
      setBus(b);
      setBridge(t);
      setGrants(g.grants || []);
      setRuns(r.runs || []);
    } catch (err) {
      setError(`诊断数据拉取失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void refreshAll();
  }, []);

  const handleSearchMemory = async () => {
    try {
      const res = await client.searchForegroundMemory(memQuery.trim(), 8);
      setMemResults(res.results || []);
      setMemStats(res.stats || null);
    } catch (err) {
      setError(`记忆检索失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const handleAddMcp = async () => {
    const cleanName = mcpName.trim();
    if (!cleanName) return;
    if (mcpTransport === "http" && !mcpUrl.trim()) return;
    if (mcpTransport === "stdio" && !mcpCommand.trim()) return;
    setMcpSaving(true);
    setError(null);
    try {
      const payload =
        mcpTransport === "http"
          ? {
              name: cleanName,
              transport: "http" as const,
              url: mcpUrl.trim(),
              enabled: true,
            }
          : {
              name: cleanName,
              transport: "stdio" as const,
              command: mcpCommand.trim(),
              args: mcpArgs
                .trim()
                .split(/\s+/)
                .filter(Boolean),
              enabled: true,
            };
      const res = await client.upsertMcpServer(payload);
      if (res.ok) {
        setMcpName("");
        setMcpCommand("");
        setMcpArgs("");
        setMcpUrl("");
        await refreshAll();
      } else if (res.error) {
        setError(res.error);
      }
    } finally {
      setMcpSaving(false);
    }
  };

  const handleProbeMcpTools = async (name: string) => {
    setMcpProbing(name);
    setError(null);
    try {
      const res = await client.listMcpTools(name);
      if (res.ok) {
        setMcpToolsPreview((prev) => ({
          ...prev,
          [name]: (res.tools || []).map((t) => t.name).filter(Boolean),
        }));
        await refreshAll();
      } else {
        setError(res.error || `MCP (${name}) 工具探测失败`);
      }
    } catch (err) {
      setError(`MCP (${name}) 工具探测失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setMcpProbing(null);
    }
  };

  const handleDeleteMcp = async (name: string) => {
    await client.deleteMcpServer(name);
    setMcpToolsPreview((prev) => {
      const next = { ...prev };
      delete next[name];
      return next;
    });
    await refreshAll();
  };

  const handleResetGrants = async () => {
    const res = await client.resetSafetyGrants();
    setGrants(res.grants || []);
  };

  const handleOpenReplay = async (runId?: string) => {
    const key = runId || "__latest__";
    setReplayBusyId(key);
    setReplayNotice(null);
    setError(null);
    try {
      const res = await client.generateDiagnosticsReplay(runId);
      if (res.ok && res.reportUrl) {
        const fullUrl = client.resolveSidecarHttpUrl(res.reportUrl);
        setReplayNotice(`已生成回放报告：${res.runId}（${res.reportPath || fullUrl}）`);
        if (window.skydiveBridge?.openExternalUrl) {
          await window.skydiveBridge.openExternalUrl(fullUrl);
        }
        await refreshAll();
      } else {
        setError(res.error || "生成离线回放报告失败");
      }
    } catch (err) {
      setError(`生成离线回放报告失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setReplayBusyId(null);
    }
  };

  const fg = metrics?.foreground;

  return (
    <Space direction="vertical" size={16} style={{ width: "100%" }}>
      <Flex justify="space-between" align="center">
        <Text type="secondary">
          实时观测全双工语音与后台执行分段延迟、AgentBus 事件流、SQLite 记忆与 MCP / Coding Agent 扩展。
        </Text>
        <Button icon={<ReloadOutlined />} loading={loading} onClick={() => void refreshAll()}>
          刷新诊断
        </Button>
      </Flex>

      {error && <Alert type="warning" showIcon message={error} />}

      {/* 1. 分段延迟遥测 */}
      <Card size="small" title="全链路分段延迟与前台遥测">
        <Row gutter={[12, 12]}>
          <Col span={6}>
            <Text type="secondary" style={{ fontSize: 12 }}>前台协议</Text>
            <div style={{ fontWeight: 600 }}>{fg?.provider || "-"}</div>
          </Col>
          <Col span={6}>
            <Text type="secondary" style={{ fontSize: 12 }}>上行 RMS / 静音略过</Text>
            <div style={{ fontWeight: 600 }}>
              {fg ? `${fg.uplinkRms.toFixed(3)} / ${fg.quietSkipped}` : "-"}
            </div>
          </Col>
          <Col span={6}>
            <Text type="secondary" style={{ fontSize: 12 }}>首音延迟 TTFA / 工具延迟</Text>
            <div style={{ fontWeight: 600 }}>
              {fg?.ttfaMs != null ? `${fg.ttfaMs} ms` : "-"} /{" "}
              {fg?.firstToolCallMs != null ? `${fg.firstToolCallMs} ms` : "-"}
            </div>
          </Col>
          <Col span={6}>
            <Text type="secondary" style={{ fontSize: 12 }}>上下文占用 / 轮转次数</Text>
            <div style={{ fontWeight: 600 }}>
              {fg ? `${Math.round(fg.contextUsageRatio * 100)}% / ${fg.rotations} 次` : "-"}
            </div>
          </Col>
        </Row>

        {metrics && Object.keys(metrics.summary).length > 0 && (
          <>
            <Divider style={{ margin: "12px 0" }} />
            <Flex wrap="wrap" gap={8}>
              {Object.entries(metrics.summary).map(([stage, st]) => (
                <Tag key={stage} color="blue">
                  {stage}: p50={st.p50 ?? "-"}ms · p95={st.p95 ?? "-"}ms ({st.count})
                </Tag>
              ))}
            </Flex>
          </>
        )}

        {metrics && metrics.recentTraces.length > 0 && (
          <>
            <Divider style={{ margin: "12px 0" }} />
            <Space direction="vertical" size={6} style={{ width: "100%" }}>
              {metrics.recentTraces.slice(0, 6).map((tr) => (
                <Flex key={tr.traceId} justify="space-between" align="center" style={{ fontSize: 12 }}>
                  <Space size={6}>
                    <Tag color={tr.status === "completed" ? "green" : tr.status === "failed" ? "red" : "processing"}>
                      {tr.route}
                    </Tag>
                    <Text ellipsis style={{ maxWidth: 280 }}>{tr.intent || tr.traceId}</Text>
                  </Space>
                  <Text type="secondary">
                    e2e={tr.metrics.e2e_ms ?? "-"}ms · act={tr.metrics.action_exec_ms ?? "-"}ms
                  </Text>
                </Flex>
              ))}
            </Space>
          </>
        )}
      </Card>

      {/* 2. AgentBus 消息总线与任务台账 */}
      <Card size="small" title="AgentBus 异步总线与任务台账">
        <Flex gap={8} wrap="wrap" style={{ marginBottom: 8 }}>
          <Tag>活跃任务：{bus?.activeTasks.length ?? 0}</Tag>
          <Tag>审计事件：{bus?.topology.auditSize ?? 0}</Tag>
          <Tag color={(bus?.topology.droppedMaxHop ?? 0) > 0 ? "orange" : "default"}>
            防回环丢弃：{bus?.topology.droppedMaxHop ?? 0}
          </Tag>
        </Flex>
        {(bus?.topology.topics || []).length > 0 ? (
          <Flex wrap="wrap" gap={6}>
            {bus!.topology.topics.map((t) => (
              <Tag key={t.topic} color="geekblue">
                {t.topic} ({t.totalCount})
              </Tag>
            ))}
          </Flex>
        ) : (
          <Text type="secondary" style={{ fontSize: 12 }}>暂无总线事件，下发任务后自动记录。</Text>
        )}
      </Card>

      {/* 3. SQLite 前台记忆混合检索 */}
      <Card size="small" title="SQLite 前台结构化记忆与轮转检索">
        <Space.Compact style={{ width: "100%", marginBottom: 10 }}>
          <Input
            placeholder="输入关键词检索历史对话、L2 摘要与操作收据..."
            value={memQuery}
            onChange={(e) => setMemQuery(e.target.value)}
            onPressEnter={() => void handleSearchMemory()}
          />
          <Button icon={<SearchOutlined />} type="primary" onClick={() => void handleSearchMemory()}>
            检索
          </Button>
        </Space.Compact>
        {memStats && (
          <Flex gap={8} style={{ marginBottom: 8 }}>
            <Tag>对话轮次：{memStats.turns}</Tag>
            <Tag>L2 摘要：{memStats.summaries}</Tag>
            <Tag>操作收据：{memStats.receipts}</Tag>
          </Flex>
        )}
        {memResults.length > 0 && (
          <Space direction="vertical" size={6} style={{ width: "100%" }}>
            {memResults.map((item, idx) => (
              <div key={idx} style={{ fontSize: 12, padding: "6px 8px", borderRadius: 6, background: "rgba(127,127,127,0.08)" }}>
                <Tag>{item.source}</Tag>
                <Text strong>{item.title}</Text>
                <div style={{ marginTop: 2, opacity: 0.8 }}>{item.text.slice(0, 180)}</div>
              </div>
            ))}
          </Space>
        )}
      </Card>

      {/* 4. MCP Client 与本地 Coding Agent 桥接 */}
      <Card size="small" title="MCP Client 与本地 Coding Agent（ACP/CLI）">
        <Text strong style={{ fontSize: 12 }}>已检测到的本地编程智能体</Text>
        <Flex wrap="wrap" gap={8} style={{ margin: "8px 0 12px 0" }}>
          {(bridge?.codingAgents || []).map((ag) => (
            <Tag key={ag.id} color={ag.installed ? "success" : "default"}>
              {ag.name} ({ag.installed ? "已安装" : "未检测到"})
            </Tag>
          ))}
        </Flex>

        <Divider style={{ margin: "10px 0" }} />
        <Flex justify="space-between" align="center" style={{ marginBottom: 8 }}>
          <Text strong style={{ fontSize: 12 }}>MCP Server 配置（stdio 常驻连接池 / Streamable HTTP & SSE）</Text>
          <Segmented
            size="small"
            value={mcpTransport}
            onChange={(val) => setMcpTransport(val === "http" ? "http" : "stdio")}
            options={[
              { label: "stdio", value: "stdio" },
              { label: "HTTP / SSE", value: "http" },
            ]}
          />
        </Flex>
        <Space direction="vertical" size={8} style={{ width: "100%" }}>
          {(bridge?.mcpServers || []).map((srv) => {
            const isHttp = srv.transport === "http" || (!srv.command && Boolean(srv.url));
            const targetText = isHttp
              ? srv.url || "-"
              : `${srv.command} ${(srv.args || []).join(" ")}`.trim();
            const probedTools = mcpToolsPreview[srv.name];
            return (
              <div key={srv.name} style={{ width: "100%" }}>
                <Flex justify="space-between" align="center" gap={8}>
                  <Space size={6} wrap>
                    <Tag color={srv.commandFound ? "green" : "orange"}>{srv.name}</Tag>
                    <Tag color={isHttp ? "purple" : "blue"}>{isHttp ? "HTTP" : "stdio"}</Tag>
                    {srv.pooled && <Tag color="cyan">常驻池在线</Tag>}
                    <Text code>{targetText}</Text>
                  </Space>
                  <Space size={4}>
                    <Button
                      size="small"
                      icon={<ApiOutlined />}
                      loading={mcpProbing === srv.name}
                      onClick={() => void handleProbeMcpTools(srv.name)}
                    >
                      探测
                    </Button>
                    <Button
                      size="small"
                      danger
                      icon={<DeleteOutlined />}
                      onClick={() => void handleDeleteMcp(srv.name)}
                    />
                  </Space>
                </Flex>
                {probedTools && (
                  <div style={{ marginTop: 4, fontSize: 11.5 }}>
                    <Text type="secondary">
                      可用工具（{probedTools.length}）：
                      {probedTools.length > 0 ? probedTools.join(", ") : "无"}
                    </Text>
                  </div>
                )}
              </div>
            );
          })}
          {mcpTransport === "http" ? (
            <Row gutter={8}>
              <Col span={6}>
                <Input
                  size="small"
                  placeholder="名称（如 docs）"
                  value={mcpName}
                  onChange={(e) => setMcpName(e.target.value)}
                />
              </Col>
              <Col span={14}>
                <Input
                  size="small"
                  placeholder="Streamable HTTP / SSE URL（如 http://127.0.0.1:3000/mcp）"
                  value={mcpUrl}
                  onChange={(e) => setMcpUrl(e.target.value)}
                />
              </Col>
              <Col span={4}>
                <Button
                  size="small"
                  type="primary"
                  block
                  icon={<PlusOutlined />}
                  loading={mcpSaving}
                  onClick={() => void handleAddMcp()}
                >
                  添加
                </Button>
              </Col>
            </Row>
          ) : (
            <Row gutter={8}>
              <Col span={6}>
                <Input
                  size="small"
                  placeholder="名称（如 fs）"
                  value={mcpName}
                  onChange={(e) => setMcpName(e.target.value)}
                />
              </Col>
              <Col span={6}>
                <Input
                  size="small"
                  placeholder="命令（如 npx）"
                  value={mcpCommand}
                  onChange={(e) => setMcpCommand(e.target.value)}
                />
              </Col>
              <Col span={8}>
                <Input
                  size="small"
                  placeholder="参数（空格分隔）"
                  value={mcpArgs}
                  onChange={(e) => setMcpArgs(e.target.value)}
                />
              </Col>
              <Col span={4}>
                <Button
                  size="small"
                  type="primary"
                  block
                  icon={<PlusOutlined />}
                  loading={mcpSaving}
                  onClick={() => void handleAddMcp()}
                >
                  添加
                </Button>
              </Col>
            </Row>
          )}
        </Space>
      </Card>

      {/* 5. 会话级安全审批授权 */}
      <Card
        size="small"
        title="离线可视化回放报告（runs/）"
        extra={
          <Button
            size="small"
            type="primary"
            icon={<ExportOutlined />}
            loading={replayBusyId === "__latest__"}
            disabled={runs.length === 0}
            onClick={() => void handleOpenReplay()}
          >
            生成并打开最新回放
          </Button>
        }
      >
        {replayNotice && (
          <Alert type="success" showIcon message={replayNotice} style={{ marginBottom: 10 }} />
        )}
        {runs.length > 0 ? (
          <Space direction="vertical" size={6} style={{ width: "100%" }}>
            {runs.slice(0, 6).map((item) => (
              <Flex
                key={item.runId}
                justify="space-between"
                align="center"
                style={{ fontSize: 12, padding: "6px 8px", borderRadius: 6, background: "rgba(127,127,127,0.06)" }}
              >
                <Space size={6} wrap>
                  <Text strong className="ms-mono">{item.runId}</Text>
                  <Tag>{item.steps} 步 / {item.actions} 动作</Tag>
                  {item.opsGroupCount > 0 && <Tag color="blue">ops_group {item.opsGroupCount}</Tag>}
                  {item.screenshotOmittedSteps > 0 && (
                    <Tag color="cyan">省截屏 {item.screenshotOmittedSteps}</Tag>
                  )}
                  {item.failures > 0 && <Tag color="red">失败 {item.failures}</Tag>}
                </Space>
                <Button
                  size="small"
                  icon={<ExportOutlined />}
                  loading={replayBusyId === item.runId}
                  onClick={() => void handleOpenReplay(item.runId)}
                >
                  打开报告
                </Button>
              </Flex>
            ))}
          </Space>
        ) : (
          <Text type="secondary" style={{ fontSize: 12 }}>
            暂无 runs/ 历史会话目录，执行任意桌面任务后即可一键生成交互式 HTML 回放报告。
          </Text>
        )}
      </Card>

      {/* 6. 会话级安全审批授权 */}
      <Card
        size="small"
        title={
          <Space>
            <SafetyCertificateOutlined />
            <span>本会话已豁免的高危操作类别</span>
          </Space>
        }
        extra={
          <Button size="small" onClick={() => void handleResetGrants()} disabled={grants.length === 0}>
            全部重置
          </Button>
        }
      >
        {grants.length > 0 ? (
          <Flex wrap="wrap" gap={6}>
            {grants.map((g) => (
              <Tag key={g} color="warning">{g}</Tag>
            ))}
          </Flex>
        ) : (
          <Text type="secondary" style={{ fontSize: 12 }}>
            当前无会话级豁免，所有高危操作都会弹出三档确认窗。
          </Text>
        )}
      </Card>
    </Space>
  );
}
