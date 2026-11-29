import { useEffect, useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert, App as AntApp, Button, Card, Col, Descriptions, Drawer, Empty, Form,
  Input, InputNumber, List, Progress, Row, Space, Spin, Statistic, Switch, Table,
  Select, Tabs, Tag, Typography,
} from "antd";
import {
  CloudSyncOutlined, ExperimentOutlined, PlayCircleOutlined, ReloadOutlined,
  StopOutlined, ThunderboltOutlined,
} from "@ant-design/icons";
import { Link, useOutletContext } from "react-router-dom";
import { api, getJson, postForm } from "../api/client";
import { useLicense } from "../api/hooks";

interface EvolutionSettings {
  enabled: boolean;
  metrics_enabled: boolean;
  account_id: string;
  metrics_cron: string;
  analysis_cron: string;
  evolution_cron: string;
  stat_window_days: number;
  max_articles: number;
  max_sources: number;
  max_per_source: number;
  lookback_days: number;
  fallback_days: number;
  max_high_topics: number;
  max_explore_topics: number;
  explore_articles: number;
  auto_discover_sources: boolean;
  auto_activate_style: boolean;
  shadow_days: number;
  comment_retention_days: number;
}

interface EvolutionSource {
  url: string;
  name?: string;
  status: string;
  topic?: string;
  reason?: string;
  recommended_topics?: string[];
  recommend_reason?: string;
  topic_name?: string;
  [key: string]: any;
}

interface EvolutionTask {
  id: number;
  kind: "sync" | "analyze" | "evolve";
  trigger: string;
  cycle_key: string;
  status: string;
  stage: string;
  current: number;
  total: number;
  started_at: string | null;
  finished_at: string | null;
  error: string | null;
  request: Record<string, any>;
  result: Record<string, any>;
}

interface EvolutionRun {
  id: number;
  mode: string;
  status: string;
  stage: string;
  current: number;
  total: number;
  started_at: string;
  finished_at: string | null;
  error: string | null;
  stats: Record<string, any>;
  logs: { timestamp: string; stage: string; detail: string }[];
  articles: Record<string, any>[];
}

interface EvolutionEvidence {
  topic_name: string;
  score_version: string;
  stat_window: { start?: string; end?: string };
  items: Record<string, any>[];
  [key: string]: any;
}

interface EvolutionStyleComparison {
  id: number;
  evolution_run_id: number;
  article_id: number;
  draft_id: number | null;
  topic_id: string;
  topic_score_id: number | null;
  baseline_style: { id?: string; name?: string; version?: number; description?: string };
  shadow_style: { id?: string; name?: string; version?: number; description?: string };
  baseline_quality_score: number | null;
  shadow_quality_score: number | null;
  status: string;
  winner: string | null;
  baseline_error: string | null;
  shadow_error: string | null;
  created_at: string;
  finished_at: string | null;
}

interface EvolutionStyleComparisonResponse {
  summary: Record<string, number>;
  items: EvolutionStyleComparison[];
}

interface EvolutionStatus {
  settings: EvolutionSettings;
  limits: Record<string, number>;
  scheduler: {
    enabled: boolean;
    running: boolean;
    licensed: boolean;
    jobs: {
      kind: EvolutionTask["kind"];
      cron: string;
      next_run_at: string | null;
      last: EvolutionTask | null;
    }[];
  };
  metrics: {
    account_id: string;
    overview: { articles: number; snapshots: number; anomalies: number; latest_stat_date: string | null };
    capability: null | { status: string; message: string };
    latest_import: Record<string, any>;
  };
  scores: Record<string, any>[];
  styles: Record<string, any>[];
  style_comparisons: Record<string, number>;
  sources: EvolutionSource[];
  candidates: EvolutionSource[];
  latest_run: EvolutionRun | null;
  runs: EvolutionRun[];
  tasks: EvolutionTask[];
  drafts: Record<string, any>[];
}

const KIND_LABELS: Record<string, string> = {
  sync: "指标同步",
  analyze: "分析评分",
  evolve: "进化运行",
};

const STATUS_LABELS: Record<string, string> = {
  pending: "等待中",
  running: "运行中",
  completed: "已完成",
  failed: "失败",
  cancelled: "已停止",
  interrupted: "已中断",
  skipped: "已跳过",
  active: "已生效",
  shadow: "影子观察",
  retired: "已退役",
  strengthen: "加强",
  maintain: "保持",
  reduce: "降低",
  explore: "探索",
  added: "已添加",
  planned: "待验证",
  verified: "已验证",
  updated: "已更新",
  protected: "人工保护",
  rejected: "已拒绝",
  health_failed: "健康检查失败",
  duplicate_domain: "同域名去重",
  drafted: "草稿",
  reviewing: "审核中",
  approved: "已批准",
  published: "已发布",
  partial: "部分完成",
};

const WINNER_LABELS: Record<string, string> = {
  shadow: "影子风格胜",
  baseline: "当前风格胜",
  tie: "持平",
};

const STATUS_COLORS: Record<string, string> = {
  pending: "default",
  running: "processing",
  completed: "success",
  failed: "error",
  cancelled: "default",
  interrupted: "warning",
  skipped: "warning",
  active: "success",
  shadow: "processing",
  retired: "default",
  strengthen: "success",
  maintain: "processing",
  reduce: "warning",
  explore: "default",
  added: "success",
  planned: "default",
  verified: "success",
  updated: "processing",
  protected: "warning",
  rejected: "error",
  health_failed: "error",
  duplicate_domain: "default",
  drafted: "processing",
  reviewing: "warning",
  approved: "success",
  published: "success",
  partial: "warning",
};

const STAGE_LABELS: Record<string, string> = {
  pending: "等待中",
  starting: "启动中",
  sync: "同步指标",
  analyze: "内容分析",
  score: "主题评分",
  learn_styles: "风格学习",
  discover_sources: "来源发现",
  select: "主题选择",
  sources: "来源准备",
  collect: "候选抓取",
  rewrite: "草稿改写",
  shadow_rewrite: "影子改写",
  grade: "草稿评分",
  shadow_grade: "影子评分",
  done: "已完成",
  completed: "已完成",
  failed: "失败",
  cancelled: "已停止",
  interrupted: "已中断",
  skipped: "已跳过",
};

const MODE_LABELS: Record<string, string> = {
  dry_run: "预演",
  execute: "正式运行",
};

function timeText(value?: string | null) {
  if (!value) return "—";
  return value.slice(0, 19).replace("T", " ");
}

function StatusTag({ status }: { status?: string }) {
  if (!status) return <Tag>未知</Tag>;
  return <Tag color={STATUS_COLORS[status]}>{STATUS_LABELS[status] || "未知"}</Tag>;
}

function WinnerTag({ winner }: { winner?: string | null }) {
  if (!winner) return <Typography.Text type="secondary">暂无结论</Typography.Text>;
  return <Tag color={winner === "shadow" ? "success" : winner === "baseline" ? "blue" : "default"}>
    {WINNER_LABELS[winner] || "暂无结论"}
  </Tag>;
}

function scoreText(value?: number | null) {
  return typeof value === "number" ? value.toFixed(1) : "暂无";
}

function stageText(stage?: string) {
  return stage ? STAGE_LABELS[stage] || "处理中" : "未知";
}

function errorText(error: any, fallback: string) {
  return error?.response?.data?.error || error?.response?.data?.message || error?.message || fallback;
}

export default function Evolution() {
  const qc = useQueryClient();
  const { message } = AntApp.useApp();
  const { data: license, isLoading: licenseLoading } = useLicense();
  const { openLicenseGuide } = useOutletContext<{ openLicenseGuide: () => void }>();
  const licensed = Boolean(
    license?.dev || license?.features?.includes("evolution"),
  );
  const [form] = Form.useForm();
  const articleLimit = Form.useWatch("max_articles", form);
  const [action, setAction] = useState("");
  const [evidenceScore, setEvidenceScore] = useState<Record<string, any> | null>(null);
  const [selectedRunId, setSelectedRunId] = useState<number | null>(null);
  const [historyTab, setHistoryTab] = useState("runs");
  const [comparisonStatus, setComparisonStatus] = useState("");
  const [selectedComparisonId, setSelectedComparisonId] = useState<number | null>(null);

  const { data, isLoading, error, refetch } = useQuery({
    queryKey: ["evolution-status"],
    queryFn: () => getJson<EvolutionStatus>("/api/evolution/status"),
    enabled: licensed,
    refetchInterval: 2000,
  });

  const settingsSignature = JSON.stringify(data?.settings || null);
  useEffect(() => {
    if (data?.settings) form.setFieldsValue(data.settings);
  }, [settingsSignature, form]);

  const evidence = useQuery({
    queryKey: ["evolution-evidence", evidenceScore?.topic_id,
      evidenceScore?.age_bucket, evidenceScore?.content_format],
    queryFn: () => getJson<EvolutionEvidence>(
      `/api/evolution/topics/${encodeURIComponent(evidenceScore!.topic_id)}/evidence`,
      {
        age_bucket: evidenceScore!.age_bucket,
        content_format: evidenceScore!.content_format,
        account_id: data?.settings.account_id,
      },
    ),
    enabled: Boolean(evidenceScore),
  });

  const selectedRun = useQuery({
    queryKey: ["evolution-run", selectedRunId],
    queryFn: () => getJson<{ run: EvolutionRun }>(
      `/api/evolution/runs/${selectedRunId}`),
    enabled: selectedRunId !== null,
  });

  const comparisons = useQuery({
    queryKey: ["evolution-comparisons", comparisonStatus],
    queryFn: () => getJson<EvolutionStyleComparisonResponse>(
      "/api/evolution/style-comparisons",
      { status: comparisonStatus || undefined, limit: 100 }),
    enabled: licensed && historyTab === "comparisons",
    refetchInterval: 5000,
  });

  const selectedComparison = useQuery({
    queryKey: ["evolution-comparison", selectedComparisonId],
    queryFn: () => getJson<{ comparison: EvolutionStyleComparison & Record<string, any> }>(
      `/api/evolution/style-comparisons/${selectedComparisonId}`),
    enabled: selectedComparisonId !== null,
  });

  const activeTask = data?.tasks.find(
    (task) => task.status === "running" || task.status === "pending");
  const activeRun = data?.latest_run
    && ["running", "pending"].includes(data.latest_run.status)
    ? data.latest_run : null;
  const busy = Boolean(activeTask || activeRun);
  const runPercent = activeRun?.total
    ? Math.min(100, Math.round(activeRun.current / activeRun.total * 100))
    : activeRun ? 5 : 0;
  const taskPercent = activeTask?.total
    ? Math.min(100, Math.round(activeTask.current / activeTask.total * 100))
    : activeTask ? 5 : 0;

  const topicNames = useMemo(
    () => new Map((data?.scores || []).map((score) => [score.topic_id, score.topic_name])),
    [data?.scores],
  );

  const sourceRows = useMemo<EvolutionSource[]>(() => {
    const configured = (data?.sources || []).map((source: EvolutionSource) => ({
      ...source,
      status: "added",
      topic: (source.recommended_topics || [])
        .map((topicId: string) => topicNames.get(topicId) || "未评分主题").join("、"),
      reason: source.recommend_reason,
    }));
    const planned = (data?.candidates || []).map((source: EvolutionSource) => ({
      ...source, status: source.status || "planned", topic: source.topic_name,
    }));
    return [...configured, ...planned];
  }, [data?.sources, data?.candidates, topicNames]);

  async function invalidate() {
    await qc.invalidateQueries({ queryKey: ["evolution-status"] });
    await qc.invalidateQueries({ queryKey: ["evolution-comparisons"] });
  }

  async function runTask(kind: EvolutionTask["kind"], retry?: EvolutionTask | null) {
    setAction(kind);
    try {
      const response = await api.post(`/api/evolution/tasks/${kind}/run`, {
        source: retry ? "retry" : "manual",
        cycle_key: retry?.cycle_key,
        request: retry?.request || (kind === "evolve" ? { mode: "execute" } : {}),
      });
      if (response.data.started) message.success(`${KIND_LABELS[kind]}已开始`);
      else message.info(`${KIND_LABELS[kind]}本轮已完成`);
      await invalidate();
    } catch (e) {
      message.error(errorText(e, "任务启动失败"));
    } finally {
      setAction("");
    }
  }

  async function runManual(mode: "dry_run" | "execute") {
    setAction(mode);
    try {
      await postForm(`/api/evolution/${mode === "dry_run" ? "dry-run" : "run"}`);
      message.success(mode === "dry_run" ? "预演已开始" : "进化运行已开始");
      await invalidate();
    } catch (e) {
      message.error(errorText(e, "进化运行启动失败"));
    } finally {
      setAction("");
    }
  }

  async function stopRun() {
    if (!activeRun) return;
    setAction("stop");
    try {
      await postForm(`/api/evolution/runs/${activeRun.id}/stop`);
      message.success("已请求停止，当前文章处理完后会安全退出");
      await invalidate();
    } catch (e) {
      message.error(errorText(e, "停止失败"));
    } finally {
      setAction("");
    }
  }

  async function saveSettings(values: EvolutionSettings) {
    setAction("save");
    try {
      await api.put("/api/evolution/settings", values);
      message.success("自我进化设置已保存");
      await invalidate();
    } catch (e) {
      message.error(errorText(e, "设置保存失败"));
    } finally {
      setAction("");
    }
  }

  if (licenseLoading) {
    return <Card><Spin style={{ display: "block", margin: "48px auto" }} /></Card>;
  }

  if (!licensed) {
    return (
      <Card>
        <Empty
          image={Empty.PRESENTED_IMAGE_SIMPLE}
          description="自我进化内容闭环是 Pro 功能">
          <Button type="primary" onClick={openLicenseGuide}>查看 Pro 授权</Button>
        </Empty>
      </Card>
    );
  }

  if (isLoading && !data) {
    return <Card><Spin style={{ display: "block", margin: "48px auto" }} /></Card>;
  }

  if (error && !data) {
    return <Alert type="error" showIcon message="自我进化状态加载失败"
      description={errorText(error, "请稍后重试")}
      action={<Button onClick={() => refetch()}>重试</Button>} />;
  }

  const capability = data?.metrics.capability;
  const syncTask = data?.tasks.find((task) => task.kind === "sync");
  const hasMetrics = Boolean(data?.metrics.overview.snapshots);
  const metricsAlert = !hasMetrics ? (
    <Alert type="info" showIcon message="还没有真实表现数据"
      description="先同步微信统计或导入 CSV/JSON。没有真实指标时，系统不会生成或使用模拟表现分。"
      action={<Space><Button size="small" onClick={() => runTask("sync")}
        loading={action === "sync"}>同步指标</Button>
        <Button size="small" href="/settings">导入引导</Button></Space>} />
  ) : capability && !["available", "no_data"].includes(capability.status) ? (
    <Alert type="warning" showIcon message="微信数据权限或同步异常"
      description={`${capability.message}。可检查权限后重试，或导入 CSV/JSON。`} />
  ) : syncTask?.status === "failed" ? (
    <Alert type="error" showIcon message="最近一次指标同步失败"
      description={syncTask.error || "请检查微信接口权限与凭据"}
      action={<Button size="small" onClick={() => runTask("sync", syncTask)}>重试</Button>} />
  ) : null;

  const scoreColumns = [
    { title: "主题", dataIndex: "topic_name", render: (v: string) => <Typography.Text strong>{v}</Typography.Text> },
    { title: "评分", dataIndex: "score", width: 150,
      render: (value: number) => <Space><Progress percent={Math.round(value)} size="small"
        style={{ width: 90 }} /><span>{value.toFixed(1)}</span></Space> },
    { title: "置信度", dataIndex: "confidence", width: 90,
      render: (value: number) => `${Math.round(value * 100)}%` },
    { title: "样本", dataIndex: "sample_count", width: 70 },
    { title: "年龄", dataIndex: "age_bucket", width: 70, render: (v: number) => `${v} 天` },
    { title: "形式", dataIndex: "content_format", width: 100 },
    { title: "建议", dataIndex: "status", width: 90, render: (v: string) => <StatusTag status={v} /> },
    { title: "证据", key: "evidence", width: 80,
      render: (_: unknown, row: Record<string, any>) => <Button type="link" size="small"
        onClick={() => setEvidenceScore(row)}>查看</Button> },
  ];

  const schedulerColumns = [
    { title: "阶段", dataIndex: "kind", width: 110,
      render: (v: string) => KIND_LABELS[v] },
    { title: "执行时间", dataIndex: "cron", width: 130 },
    { title: "下次执行", dataIndex: "next_run_at", width: 170,
      render: (v: string | null) => timeText(v) },
    { title: "最近状态", key: "last", width: 190,
      render: (_: unknown, row: Record<string, any>) => row.last
        ? <Space><StatusTag status={row.last.status} /><span>{timeText(row.last.finished_at || row.last.started_at)}</span></Space>
        : <Typography.Text type="secondary">尚未执行</Typography.Text> },
    { title: "操作", key: "action", width: 100,
      render: (_: unknown, row: Record<string, any>) => {
        const retry = row.last && ["failed", "skipped", "interrupted"].includes(row.last.status)
          ? row.last : null;
        return <Button size="small" loading={action === row.kind}
          onClick={() => runTask(row.kind, retry)}>{retry ? "补跑" : "执行"}</Button>;
      } },
  ];

  const sourceColumns = [
    { title: "来源", dataIndex: "name", ellipsis: true },
    { title: "主题", dataIndex: "topic", ellipsis: true },
    { title: "状态", dataIndex: "status", width: 100,
      render: (v: string) => <StatusTag status={v} /> },
    { title: "说明", dataIndex: "reason", ellipsis: true },
  ];

  const styleColumns = [
    { title: "风格", dataIndex: "name", ellipsis: true },
    { title: "主题", dataIndex: "topic_id", ellipsis: true,
      render: (v: string) => topicNames.get(v) || "未评分主题" },
    { title: "版本", dataIndex: "version", width: 70 },
    { title: "状态", dataIndex: "status", width: 90,
      render: (v: string) => <StatusTag status={v} /> },
    { title: "样本", dataIndex: "sample_count", width: 70 },
    { title: "创建时间", dataIndex: "created_at", width: 170,
      render: timeText },
  ];

  const runColumns = [
    { title: "运行", dataIndex: "id", width: 80, render: (v: number) => `#${v}` },
    { title: "模式", dataIndex: "mode", width: 100,
      render: (v: string) => MODE_LABELS[v] || v },
    { title: "状态", dataIndex: "status", width: 100,
      render: (v: string) => <StatusTag status={v} /> },
    { title: "阶段", dataIndex: "stage", width: 120, render: stageText },
    { title: "进度", key: "progress", width: 130,
      render: (_: unknown, row: EvolutionRun) => row.total
        ? <Progress percent={Math.min(100, Math.round(row.current / row.total * 100))}
          size="small" /> : "—" },
    { title: "开始时间", dataIndex: "started_at", width: 170, render: timeText },
    { title: "详情", key: "detail", width: 80,
      render: (_: unknown, row: EvolutionRun) => <Button type="link" size="small"
        onClick={() => setSelectedRunId(row.id)}>查看</Button> },
  ];

  const comparisonColumns = [
    { title: "运行", dataIndex: "evolution_run_id", width: 80,
      render: (value: number) => `#${value}` },
    { title: "主题", dataIndex: "topic_id", width: 110, ellipsis: true,
      render: (value: string) => topicNames.get(value) || "未评分主题" },
    { title: "风格对照", key: "styles", width: 190,
      render: (_: unknown, row: EvolutionStyleComparison) => (
        <Space direction="vertical" size={0}>
          <span>当前：{row.baseline_style.name || "默认风格"} v{row.baseline_style.version || 1}</span>
          <span>影子：{row.shadow_style.name || "影子风格"} v{row.shadow_style.version || 1}</span>
        </Space>
      ) },
    { title: "质量分", key: "quality", width: 120,
      render: (_: unknown, row: EvolutionStyleComparison) => (
        <span>{scoreText(row.baseline_quality_score)} → {scoreText(row.shadow_quality_score)}</span>
      ) },
    { title: "结果", key: "result", width: 150,
      render: (_: unknown, row: EvolutionStyleComparison) => (
        <Space size={4} wrap><StatusTag status={row.status} /><WinnerTag winner={row.winner} /></Space>
      ) },
    { title: "详情", key: "detail", width: 90,
      render: (_: unknown, row: EvolutionStyleComparison) => <Button type="link" size="small"
        onClick={() => setSelectedComparisonId(row.id)}>查看对照</Button> },
  ];

  const comparisonDetail = selectedComparison.data?.comparison;
  const baselineOutput = comparisonDetail?.baseline_output || {};
  const shadowOutput = comparisonDetail?.shadow_output || {};

  return (
    <Space direction="vertical" size="large" style={{ width: "100%" }}>
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start" }}>
        <div>
          <Typography.Title level={2} style={{ margin: 0 }}>自我进化</Typography.Title>
          <Typography.Paragraph type="secondary" style={{ margin: "6px 0 0" }}>
            用真实阅读与评论表现选择主题，生成草稿后仍需人工审核发布。
          </Typography.Paragraph>
        </div>
        <Button icon={<ReloadOutlined />} onClick={() => refetch()}>刷新状态</Button>
      </div>

      {metricsAlert}

      <Row gutter={[16, 16]}>
        <Col xs={24} sm={12} xl={6}><Card size="small"><Statistic title="指标快照"
          value={data?.metrics.overview.snapshots || 0} /></Card></Col>
        <Col xs={24} sm={12} xl={6}><Card size="small"><Statistic title="已评分主题"
          value={data?.scores.length || 0} /></Card></Col>
        <Col xs={24} sm={12} xl={6}><Card size="small"><Statistic title="生效风格"
          value={data?.styles.filter((style) => style.status === "active").length || 0} /></Card></Col>
        <Col xs={24} sm={12} xl={6}><Card size="small"><Statistic title="进化草稿"
          value={data?.drafts.length || 0} /></Card></Col>
      </Row>

      <Row gutter={[16, 16]} align="top">
        <Col xs={24} xl={16}>
          <Card title="三阶段调度" size="small"
            extra={<Tag color={data?.scheduler.running ? "success" : "default"}>
              {data?.scheduler.running ? "调度器运行中" : "调度器未启动"}</Tag>}>
            <Table rowKey="kind" size="small" pagination={false}
              dataSource={data?.scheduler.jobs || []} columns={schedulerColumns} />
            {!data?.settings.enabled && <Alert type="info" showIcon style={{ marginTop: 12 }}
              message="自动调度未开启" description="仍可手动执行；开启后按指标同步、分析评分、进化运行顺序自动运行。" />}
          </Card>
        </Col>
        <Col xs={24} xl={8}>
          <Card title="手动控制" size="small">
            <Space wrap>
              <Button icon={<CloudSyncOutlined />} loading={action === "sync"}
                disabled={busy} onClick={() => runTask("sync")}>同步指标</Button>
              <Button icon={<ThunderboltOutlined />} loading={action === "analyze"}
                disabled={busy} onClick={() => runTask("analyze")}>分析评分</Button>
              <Button icon={<ExperimentOutlined />} loading={action === "dry_run"}
                disabled={busy} onClick={() => runManual("dry_run")}>Dry-run</Button>
              <Button type="primary" icon={<PlayCircleOutlined />} loading={action === "execute"}
                disabled={busy} onClick={() => runManual("execute")}>正式运行</Button>
              <Button danger icon={<StopOutlined />} loading={action === "stop"}
                disabled={!activeRun} onClick={stopRun}>停止</Button>
            </Space>
            <Alert type="warning" showIcon style={{ marginTop: 16 }}
              message="不会自动发布" description="正式运行只生成草稿并保存归因，发布仍需在草稿编辑页人工审核后操作。" />
          </Card>
        </Col>
      </Row>

      <Row gutter={[16, 16]} align="top">
        <Col xs={24} xl={16}>
          <Card title="主题表现与证据" size="small">
            <Table rowKey={(row) => `${row.topic_id}-${row.age_bucket}-${row.content_format}`}
              size="small" pagination={{ pageSize: 10 }} dataSource={data?.scores || []}
              columns={scoreColumns} locale={{ emptyText: "还没有主题评分，请先同步指标并完成分析" }} />
          </Card>
        </Col>
        <Col xs={24} xl={8}>
          <Card title="自我进化设置" size="small">
            <Form form={form} layout="vertical" onFinish={saveSettings}
              initialValues={data?.settings}>
              <Form.Item name="enabled" label="启用自动调度" valuePropName="checked">
                <Switch />
              </Form.Item>
              <Form.Item name="metrics_enabled" label="自动同步微信指标" valuePropName="checked">
                <Switch />
              </Form.Item>
              <Form.Item name="account_id" label="公众号账号 ID">
                <Input placeholder="留空时使用微信 AppID" />
              </Form.Item>
              <Form.Item name="metrics_cron" label="指标同步时间" extra="每天一次的五段 cron">
                <Input />
              </Form.Item>
              <Form.Item name="analysis_cron" label="分析评分时间">
                <Input />
              </Form.Item>
              <Form.Item name="evolution_cron" label="进化运行时间">
                <Input />
              </Form.Item>
              <Form.Item name="stat_window_days" label="评分统计窗口（天）">
                <InputNumber min={1} max={data?.limits.stat_window_days || 365} style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="max_articles" label="每轮最多文章数">
                <InputNumber min={1} max={data?.limits.max_articles || 10} style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="max_sources" label="最多来源数">
                <InputNumber min={1} max={data?.limits.max_sources || 5} style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="max_per_source" label="单来源最多文章数">
                <InputNumber min={1} max={data?.limits.max_per_source || 3} style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="lookback_days" label="初始抓取窗口（天）">
                <InputNumber min={1} max={365} style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="fallback_days" label="扩大抓取窗口（天）">
                <InputNumber min={1} max={3650} style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="max_high_topics" label="最多加强主题数">
                <InputNumber min={0} max={data?.limits.max_high_topics || 2} style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="max_explore_topics" label="最多探索主题数">
                <InputNumber min={0} max={data?.limits.max_explore_topics || 1} style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="explore_articles" label="探索主题文章配额"
                extra={`不得超过每轮最多文章数 ${articleLimit || 10} 篇。`}>
                <InputNumber min={0}
                  max={Math.min(data?.limits.explore_articles || 2, articleLimit || 10)}
                  style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="auto_discover_sources" label="自动发现高分主题来源" valuePropName="checked">
                <Switch />
              </Form.Item>
              <Form.Item name="auto_activate_style" label="自动切换成熟风格" valuePropName="checked">
                <Switch />
              </Form.Item>
              <Form.Item name="shadow_days" label="风格影子观察天数">
                <InputNumber min={0} max={365} style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="comment_retention_days" label="评论数据保留天数"
                extra="当前仅保存策略，不自动删除历史数据。">
                <InputNumber min={1} max={3650} style={{ width: "100%" }} />
              </Form.Item>
              <Button type="primary" htmlType="submit" loading={action === "save"}
                style={{ width: "100%" }}>保存设置</Button>
            </Form>
          </Card>
        </Col>
      </Row>

      <Card title="当前运行" size="small">
        {activeRun ? (
          <Space direction="vertical" style={{ width: "100%" }} size="small">
            <Space><Tag color="processing">运行 #{activeRun.id}</Tag><span>{stageText(activeRun.stage)}</span></Space>
            <Progress percent={runPercent} status="active" />
            <div style={{ maxHeight: 220, overflowY: "auto", background: "#1e1e1e",
              color: "#ddd", padding: 12, borderRadius: 6, fontFamily: "Menlo, Consolas, monospace",
              fontSize: 12, lineHeight: 1.7 }}>
              {(activeRun.logs || []).slice(-30).map((log, index) => (
                <div key={`${log.timestamp}-${index}`}>{timeText(log.timestamp)} [{stageText(log.stage)}] {log.detail}</div>
              ))}
            </div>
          </Space>
        ) : activeTask ? (
          <Space direction="vertical" style={{ width: "100%" }}>
            <Space><Tag color="processing">{KIND_LABELS[activeTask.kind]}</Tag><span>{stageText(activeTask.stage)}</span></Space>
            <Progress percent={taskPercent} status="active" />
            {activeTask.error && <Alert type="error" showIcon message={activeTask.error} />}
          </Space>
        ) : data?.latest_run ? (
          <Space direction="vertical">
            <Space><StatusTag status={data.latest_run.status} /><span>最近运行 #{data.latest_run.id}</span></Space>
            {data.latest_run.error && <Alert type="error" showIcon message={data.latest_run.error} />}
            {data.latest_run.stats?.skip_reason && <Alert type="info" showIcon
              message={data.latest_run.stats.skip_reason} />}
          </Space>
        ) : <Empty description="还没有进化运行" image={Empty.PRESENTED_IMAGE_SIMPLE} />}
      </Card>

      <Row gutter={[16, 16]} align="top">
        <Col xs={24} xl={12}>
          <Card size="small">
            <Tabs items={[
              { key: "sources", label: "推荐来源", children: (
                <Table rowKey={(row) => `${row.status}-${row.url}-${row.topic_name || ""}`}
                  size="small" pagination={false}
                  dataSource={sourceRows} columns={sourceColumns}
                  locale={{ emptyText: "暂无推荐来源" }} />
              ) },
              { key: "styles", label: "主题风格", children: (
                <Table rowKey="id" size="small" pagination={{ pageSize: 8 }}
                  dataSource={data?.styles || []} columns={styleColumns}
                  locale={{ emptyText: "暂无主题风格档案" }} />
              ) },
            ]} />
          </Card>
        </Col>
        <Col xs={24} xl={12}>
          <Card size="small">
            <Tabs activeKey={historyTab} onChange={setHistoryTab} items={[
              { key: "runs", label: "运行记录", children: (
                <Table rowKey="id" size="small" pagination={{ pageSize: 8 }}
                  dataSource={data?.runs || []} columns={runColumns}
                  locale={{ emptyText: "暂无运行记录" }} />
              ) },
              { key: "drafts", label: "产出草稿", children: data?.drafts.length ? (
                <List size="small" dataSource={data.drafts} renderItem={(draft) => (
                  <List.Item>
                    <List.Item.Meta
                      title={<Link to={`/drafts/${draft.id}/edit`}>#{draft.id} · {draft.title_cn || draft.article_title || "未命名草稿"}</Link>}
                      description={<Space wrap><StatusTag status={draft.status} />
                        <span>{topicNames.get(draft.topic_id) || "未评分主题"}</span><span>{timeText(draft.updated_at)}</span></Space>}
                    />
                  </List.Item>
                )} />
              ) : <Empty description="暂无进化草稿" image={Empty.PRESENTED_IMAGE_SIMPLE} /> },
              { key: "comparisons", label: "影子对照", children: (
                <Space direction="vertical" style={{ width: "100%" }}>
                  <Space wrap>
                    <Select aria-label="对照状态" size="small" value={comparisonStatus}
                      onChange={setComparisonStatus} style={{ width: 130 }}
                      options={[
                        { value: "", label: "全部状态" },
                        { value: "completed", label: "已完成" },
                        { value: "partial", label: "部分完成" },
                        { value: "failed", label: "失败" },
                        { value: "pending", label: "等待中" },
                      ]} />
                    <Typography.Text type="secondary">
                      共 {comparisons.data?.summary.total ?? data?.style_comparisons.total ?? 0} 次，
                      完成 {comparisons.data?.summary.completed ?? data?.style_comparisons.completed ?? 0} 次，
                      影子胜 {comparisons.data?.summary.shadow_wins ?? data?.style_comparisons.shadow_wins ?? 0} 次
                    </Typography.Text>
                  </Space>
                  <Typography.Paragraph type="secondary" style={{ marginBottom: 0 }}>
                    质量分用于风格切换前对照，真实阅读表现仍需人工发布后回流。
                  </Typography.Paragraph>
                  {comparisons.isLoading ? <Spin /> : comparisons.error ? (
                    <Alert type="error" showIcon message="影子对照加载失败"
                      description={errorText(comparisons.error, "请稍后重试")}
                      action={<Button size="small" onClick={() => comparisons.refetch()}>重试</Button>} />
                  ) : (
                    <Table rowKey="id" size="small" scroll={{ x: 720 }}
                      pagination={{ pageSize: 8 }}
                      dataSource={comparisons.data?.items || []} columns={comparisonColumns}
                      locale={{ emptyText: "暂无影子对照，正式运行且存在 shadow 风格时生成" }} />
                  )}
                </Space>
              ) },
            ]} />
          </Card>
        </Col>
      </Row>

      <Drawer title="主题评分证据" width={760} open={Boolean(evidenceScore)}
        onClose={() => setEvidenceScore(null)} destroyOnClose>
        {evidence.isLoading ? <Spin /> : evidence.error ? (
          <Alert type="error" showIcon message={errorText(evidence.error, "证据加载失败")} />
        ) : (
          <Space direction="vertical" style={{ width: "100%" }}>
            <Typography.Paragraph style={{ marginBottom: 0 }}>
              主题：{evidence.data?.topic_name || evidenceScore?.topic_name} · 评分版本：{evidence.data?.score_version}
            </Typography.Paragraph>
            <Table rowKey={(row) => row.published_content_id} size="small"
              dataSource={evidence.data?.items || []} pagination={{ pageSize: 10 }}
              columns={[
                { title: "文章", dataIndex: "title", ellipsis: true },
                { title: "得分", dataIndex: "score", width: 80 },
                { title: "实际年龄", dataIndex: "age_days", width: 90,
                  render: (v: number) => `${v} 天` },
                { title: "阅读指数", dataIndex: "read_index", width: 90 },
                { title: "评论指数", dataIndex: "comment_index", width: 90 },
              ]} />
          </Space>
        )}
      </Drawer>

      <Drawer title={`进化运行 #${selectedRunId || ""}`} width={760}
        open={selectedRunId !== null} onClose={() => setSelectedRunId(null)} destroyOnClose>
        {selectedRun.isLoading ? <Spin /> : selectedRun.data ? (
          <Space direction="vertical" style={{ width: "100%" }}>
            <Space wrap><StatusTag status={selectedRun.data.run.status} />
              <Tag>{MODE_LABELS[selectedRun.data.run.mode] || selectedRun.data.run.mode}</Tag><span>{stageText(selectedRun.data.run.stage)}</span></Space>
            {selectedRun.data.run.error && <Alert type="error" showIcon
              message={selectedRun.data.run.error} />}
            <Descriptions size="small" column={1}>
              <Descriptions.Item label="开始时间">{timeText(selectedRun.data.run.started_at)}</Descriptions.Item>
              <Descriptions.Item label="结束时间">{timeText(selectedRun.data.run.finished_at)}</Descriptions.Item>
              <Descriptions.Item label="归档 / 草稿">
                {selectedRun.data.run.stats?.archived || 0} / {selectedRun.data.run.stats?.drafted || 0}
              </Descriptions.Item>
            </Descriptions>
            <div style={{ background: "#1e1e1e", color: "#ddd", padding: 12,
              borderRadius: 6, maxHeight: 420, overflowY: "auto",
              fontFamily: "Menlo, Consolas, monospace", fontSize: 12, lineHeight: 1.7 }}>
              {(selectedRun.data.run.logs || []).map((log, index) => (
                <div key={`${log.timestamp}-${index}`}>{timeText(log.timestamp)} [{stageText(log.stage)}] {log.detail}</div>
              ))}
            </div>
          </Space>
        ) : null}
      </Drawer>

      <Drawer title={`影子风格对照 #${selectedComparisonId || ""}`} width={960}
        open={selectedComparisonId !== null} onClose={() => setSelectedComparisonId(null)}
        destroyOnClose>
        {selectedComparison.isLoading ? <Spin /> : selectedComparison.error ? (
          <Alert type="error" showIcon message="对照详情加载失败"
            description={errorText(selectedComparison.error, "请稍后重试")} />
        ) : comparisonDetail ? (
          <Space direction="vertical" style={{ width: "100%" }}>
            <Space wrap>
              <StatusTag status={comparisonDetail.status} />
              <WinnerTag winner={comparisonDetail.winner} />
              <span>运行 #{comparisonDetail.evolution_run_id}</span>
              {comparisonDetail.draft_id && <Link to={`/drafts/${comparisonDetail.draft_id}/edit`}>
                查看正式草稿 #{comparisonDetail.draft_id}
              </Link>}
            </Space>
            <Descriptions size="small" column={2}>
              <Descriptions.Item label="主题">
                {topicNames.get(comparisonDetail.topic_id) || "未评分主题"}
              </Descriptions.Item>
              <Descriptions.Item label="完成时间">{timeText(comparisonDetail.finished_at)}</Descriptions.Item>
              <Descriptions.Item label="当前风格质量分">{scoreText(comparisonDetail.baseline_quality_score)}</Descriptions.Item>
              <Descriptions.Item label="影子风格质量分">{scoreText(comparisonDetail.shadow_quality_score)}</Descriptions.Item>
            </Descriptions>
            <Typography.Paragraph type="secondary" style={{ marginBottom: 0 }}>
              正文为当时的生成快照。正式草稿只保存当前风格结果，影子结果不会直接发布。
            </Typography.Paragraph>
            <Row gutter={[16, 16]}>
              <Col xs={24} md={12}>
                <Card size="small" title={`当前风格 · ${comparisonDetail.baseline_style.name || "默认风格"}`}>
                  <Space direction="vertical" style={{ width: "100%" }}>
                    <Typography.Text type="secondary">
                      v{comparisonDetail.baseline_style.version || 1} · {comparisonDetail.baseline_style.description || "使用当前已生效风格指令"}
                    </Typography.Text>
                    <Typography.Text strong>{(baselineOutput.title_candidates || []).join(" / ") || "暂无候选标题"}</Typography.Text>
                    {baselineOutput.digest && <Typography.Text type="secondary">{baselineOutput.digest}</Typography.Text>}
                    <div style={{ whiteSpace: "pre-wrap", maxHeight: 420, overflowY: "auto" }}>
                      {baselineOutput.body_md || "暂无正文快照"}
                    </div>
                    {comparisonDetail.baseline_error && <Alert type="error" showIcon
                      message="当前风格生成失败" description={comparisonDetail.baseline_error} />}
                    {baselineOutput.quality_error && <Alert type="warning" showIcon
                      message="当前风格评分失败" description={baselineOutput.quality_error} />}
                  </Space>
                </Card>
              </Col>
              <Col xs={24} md={12}>
                <Card size="small" title={`影子风格 · ${comparisonDetail.shadow_style.name || "影子风格"}`}>
                  <Space direction="vertical" style={{ width: "100%" }}>
                    <Typography.Text type="secondary">
                      v{comparisonDetail.shadow_style.version || 1} · {comparisonDetail.shadow_style.description || "使用影子风格指令"}
                    </Typography.Text>
                    <Typography.Text strong>{(shadowOutput.title_candidates || []).join(" / ") || "暂无候选标题"}</Typography.Text>
                    {shadowOutput.digest && <Typography.Text type="secondary">{shadowOutput.digest}</Typography.Text>}
                    <div style={{ whiteSpace: "pre-wrap", maxHeight: 420, overflowY: "auto" }}>
                      {shadowOutput.body_md || "暂无正文快照"}
                    </div>
                    {comparisonDetail.shadow_error && <Alert type="error" showIcon
                      message="影子风格生成失败" description={comparisonDetail.shadow_error} />}
                    {shadowOutput.quality_error && <Alert type="warning" showIcon
                      message="影子风格评分失败" description={shadowOutput.quality_error} />}
                  </Space>
                </Card>
              </Col>
            </Row>
          </Space>
        ) : null}
      </Drawer>
    </Space>
  );
}
