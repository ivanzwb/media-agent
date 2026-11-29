import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App as AntApp } from "antd";
import { MemoryRouter, Outlet, Route, Routes } from "react-router-dom";
import Evolution from "./Evolution";

const mocks = vi.hoisted(() => ({
  getJson: vi.fn(),
  postForm: vi.fn(),
  api: { post: vi.fn(), put: vi.fn() },
  license: { active: true, dev: false, features: ["evolution"] as string[] },
  openLicenseGuide: vi.fn(),
}));

vi.mock("../api/client", () => ({
  getJson: mocks.getJson,
  postForm: mocks.postForm,
  api: mocks.api,
}));

vi.mock("../api/hooks", () => ({
  useLicense: () => ({ data: mocks.license, isLoading: false }),
}));

function makeStatus(): any {
  const settings = {
    enabled: false,
    metrics_enabled: true,
    account_id: "",
    metrics_cron: "10 9 * * *",
    analysis_cron: "30 9 * * *",
    evolution_cron: "0 10 * * *",
    stat_window_days: 30,
    max_articles: 10,
    max_sources: 5,
    max_per_source: 3,
    lookback_days: 7,
    fallback_days: 30,
    max_high_topics: 1,
    max_explore_topics: 1,
    explore_articles: 2,
    auto_discover_sources: true,
    auto_activate_style: false,
    shadow_days: 7,
    comment_retention_days: 90,
  };
  const run = {
    id: 1,
    mode: "execute",
    status: "completed",
    stage: "done",
    current: 1,
    total: 1,
    started_at: "2026-11-27T10:00:00+00:00",
    finished_at: "2026-11-27T10:01:00+00:00",
    error: null,
    stats: { archived: 1, drafted: 1 },
    logs: [{ timestamp: "2026-11-27T10:01:00+00:00", stage: "done", detail: "运行完成" }],
    articles: [],
  };
  return {
    settings,
    limits: {
      stat_window_days: 365,
      max_articles: 10,
      max_sources: 5,
      max_per_source: 3,
      max_high_topics: 2,
      max_explore_topics: 1,
      explore_articles: 2,
    },
    scheduler: {
      enabled: false,
      running: false,
      licensed: true,
      jobs: [
        { kind: "sync", cron: "10 9 * * *", next_run_at: null, last: null },
        { kind: "analyze", cron: "30 9 * * *", next_run_at: null, last: null },
        { kind: "evolve", cron: "0 10 * * *", next_run_at: null, last: null },
      ],
    },
    metrics: {
      account_id: "",
      overview: { articles: 0, snapshots: 0, anomalies: 0, latest_stat_date: null },
      capability: null,
      latest_import: {},
    },
    scores: [],
    styles: [],
    style_comparisons: {
      total: 0, completed: 0, partial: 0, failed: 0, pending: 0,
      shadow_wins: 0, baseline_wins: 0, ties: 0,
    },
    sources: [],
    candidates: [],
    latest_run: null,
    runs: [],
    tasks: [],
    drafts: [],
    run,
  };
}

function renderPage() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <AntApp>
        <MemoryRouter initialEntries={["/evolution"]}>
          <Routes>
            <Route element={<Outlet context={{ openLicenseGuide: mocks.openLicenseGuide }} />}>
              <Route path="/evolution" element={<Evolution />} />
            </Route>
          </Routes>
        </MemoryRouter>
      </AntApp>
    </QueryClientProvider>,
  );
  return queryClient;
}

beforeEach(() => {
  mocks.license.active = true;
  mocks.license.features = ["evolution"];
  mocks.getJson.mockReset();
  mocks.postForm.mockReset().mockResolvedValue({ started: true });
  mocks.api.post.mockReset().mockResolvedValue({ data: { started: true } });
  mocks.api.put.mockReset().mockResolvedValue({ data: { ok: true } });
  mocks.getJson.mockImplementation((url: string) => {
    if (url === "/api/evolution/status") return Promise.resolve(makeStatus());
    return Promise.reject(new Error(`Unexpected request: ${url}`));
  });
});

describe("Evolution page", { timeout: 120_000 }, () => {
  it("gates the page behind the evolution feature without loading status", () => {
    mocks.license.active = false;
    mocks.license.features = [];
    renderPage();

    expect(screen.getByText("自我进化内容闭环是 Pro 功能")).toBeTruthy();
    expect(mocks.getJson).not.toHaveBeenCalled();
  });

  it("shows actionable empty states and keeps automatic publication disabled", async () => {
    renderPage();

    expect(await screen.findByText("还没有真实表现数据")).toBeTruthy();
    expect(screen.getByText("自动调度未开启")).toBeTruthy();
    expect(screen.getByText("不会自动发布")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "自动发布" })).toBeNull();
  });

  it("preserves dirty settings across polling and saves the complete form", async () => {
    const user = userEvent.setup();
    const queryClient = renderPage();
    const accountInput = await screen.findByLabelText("公众号账号 ID");
    const articleInput = screen.getByLabelText("每轮最多文章数") as HTMLInputElement;

    await user.type(accountInput, "wx-ui-test");
    await user.clear(articleInput);
    await user.type(articleInput, "7");

    act(() => {
      queryClient.setQueryData(["evolution-status"], makeStatus());
    });
    expect(articleInput.value).toBe("7");

    await user.click(screen.getByRole("button", { name: "保存设置" }));
    await waitFor(() => expect(mocks.api.put).toHaveBeenCalledWith(
      "/api/evolution/settings",
      expect.objectContaining({
        account_id: "wx-ui-test",
        max_articles: 7,
        max_high_topics: 1,
        max_explore_topics: 1,
        explore_articles: 2,
      }),
    ));
  });

  it("uses the manual dry-run and execute endpoints", async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText("还没有真实表现数据");

    await user.click(screen.getByRole("button", { name: /Dry-run/ }));
    await waitFor(() => expect(mocks.postForm).toHaveBeenCalledWith("/api/evolution/dry-run"));

    await user.click(screen.getByRole("button", { name: /正式运行/ }));
    await waitFor(() => expect(mocks.postForm).toHaveBeenCalledWith("/api/evolution/run"));
  });

  it("retries a failed stage with its original request", async () => {
    const user = userEvent.setup();
    const status = makeStatus();
    const request = { stat_date: "2026-11-02", account_id: "wx-original" };
    status.scheduler.jobs[0].last = {
      id: 8, kind: "sync", status: "failed", cycle_key: "date-2026-11-02", request,
    };
    mocks.getJson.mockImplementation((url: string) => {
      if (url === "/api/evolution/status") return Promise.resolve(status);
      return Promise.reject(new Error(`Unexpected request: ${url}`));
    });
    renderPage();
    await screen.findByText("还没有真实表现数据");

    await user.click(screen.getByRole("button", { name: /补\s*跑/ }));
    await waitFor(() => expect(mocks.api.post).toHaveBeenCalledWith(
      "/api/evolution/tasks/sync/run",
      { source: "retry", cycle_key: "date-2026-11-02", request },
    ));
  });

  it("shows shadow comparisons and both output snapshots", async () => {
    const status = makeStatus();
    status.scores = [{
      topic_id: "topic-ai", topic_name: "人工智能", score: 82.4,
      confidence: 0.8, sample_count: 4, age_bucket: 7,
      content_format: "deep_report", status: "strengthen",
    }];
    status.style_comparisons = {
      total: 1, completed: 1, partial: 0, failed: 0, pending: 0,
      shadow_wins: 1, baseline_wins: 0, ties: 0,
    };
    const comparison = {
      id: 4,
      evolution_run_id: 1,
      article_id: 8,
      draft_id: 9,
      topic_id: "topic-ai",
      topic_score_id: 2,
      baseline_style: { name: "当前实操风", version: 1, description: "先结论后步骤" },
      shadow_style: { name: "候选实操风", version: 2, description: "更短的段落" },
      baseline_quality_score: 72,
      shadow_quality_score: 81,
      status: "completed",
      winner: "shadow",
      baseline_error: null,
      shadow_error: null,
      created_at: "2026-11-27T10:00:00+00:00",
      finished_at: "2026-11-27T10:01:00+00:00",
    };
    mocks.getJson.mockImplementation((url: string) => {
      if (url === "/api/evolution/status") return Promise.resolve(status);
      if (url === "/api/evolution/style-comparisons") {
        return Promise.resolve({ summary: status.style_comparisons, items: [comparison] });
      }
      if (url === "/api/evolution/style-comparisons/4") {
        return Promise.resolve({
          comparison: {
            ...comparison,
            baseline_output: {
              title_candidates: ["当前标题"], digest: "当前摘要", body_md: "当前风格正文",
            },
            shadow_output: {
              title_candidates: ["影子标题"], digest: "影子摘要", body_md: "影子风格正文",
            },
          },
        });
      }
      return Promise.reject(new Error(`Unexpected request: ${url}`));
    });

    renderPage();
    await screen.findByText("还没有真实表现数据");

    fireEvent.click(screen.getByText("影子对照"));

    expect(await screen.findByText("当前：当前实操风 v1")).toBeTruthy();
    expect(screen.getByText("影子：候选实操风 v2")).toBeTruthy();
    expect(screen.getByText("72.0 → 81.0")).toBeTruthy();
    expect(screen.getByText("影子风格胜")).toBeTruthy();
    expect(mocks.getJson).toHaveBeenCalledWith(
      "/api/evolution/style-comparisons",
      { status: undefined, limit: 100 },
    );

    fireEvent.click(screen.getByText("查看对照"));
    expect(await screen.findByText("影子风格对照 #4")).toBeTruthy();
    expect(await screen.findByText("当前风格正文")).toBeTruthy();
    expect(await screen.findByText("影子风格正文")).toBeTruthy();
    expect(screen.getByText("查看正式草稿 #9")).toBeTruthy();
  });

  it("shows scores, evidence, sources, styles, runs and review drafts", async () => {
    const status = makeStatus();
    Object.assign(status.metrics.overview, {
      articles: 1,
      snapshots: 2,
      latest_stat_date: "2026-11-27",
    });
    status.metrics.capability = { status: "available", message: "接口可用" };
    status.scores = [{
      topic_id: "topic-ai",
      topic_name: "人工智能",
      score: 82.4,
      confidence: 0.8,
      sample_count: 4,
      age_bucket: 7,
      content_format: "deep_report",
      status: "strengthen",
    }];
    status.styles = [{
      id: "style-ai-1",
      topic_id: "topic-ai",
      name: "深度科技报道",
      version: 1,
      status: "shadow",
      sample_count: 4,
      created_at: "2026-11-27T09:30:00+00:00",
    }];
    status.sources = [{
      name: "AI 观察",
      url: "https://example.com/ai",
      recommended_topics: ["topic-ai"],
      recommend_reason: "主题样本验证通过",
    }];
    status.candidates = [{
      name: "机器人周刊",
      url: "https://example.org/robotics",
      topic_name: "人工智能",
      status: "verified",
      reason: "来源可达且主题相关",
    }];
    status.latest_run = status.run;
    status.runs = [status.run];
    status.drafts = [{
      id: 9,
      title_cn: "进化草稿",
      status: "drafted",
      topic_id: "topic-ai",
      updated_at: "2026-11-27T10:01:00+00:00",
    }];
    mocks.getJson.mockImplementation((url: string) => {
      if (url === "/api/evolution/status") return Promise.resolve(status);
      if (url.includes("/evidence")) {
        return Promise.resolve({
          topic_name: "人工智能",
          score_version: "1",
          stat_window: { start: "2026-10-28", end: "2026-11-27" },
          items: [{
            published_content_id: 3,
            title: "样本文章",
            score: 84.2,
            age_days: 7,
            read_index: 91,
            comment_index: 78,
          }],
        });
      }
      if (url === "/api/evolution/runs/1") return Promise.resolve({ run: status.run });
      return Promise.reject(new Error(`Unexpected request: ${url}`));
    });

    renderPage();

    expect((await screen.findAllByText("人工智能")).length).toBeGreaterThan(0);
    expect(screen.getByText("已验证")).toBeTruthy();

    fireEvent.click(screen.getByText("主题风格"));
    expect(screen.getByText("影子观察")).toBeTruthy();

    fireEvent.click(screen.getByText("产出草稿"));
    expect(screen.getByText("#9 · 进化草稿")).toBeTruthy();

    fireEvent.click(screen.getAllByText("查看")[0]);
    expect(await screen.findByText("样本文章")).toBeTruthy();
    expect(mocks.getJson).toHaveBeenCalledWith(
      expect.stringContaining("/api/evolution/topics/topic-ai/evidence"),
      expect.objectContaining({ age_bucket: 7, content_format: "deep_report" }),
    );

    fireEvent.click(document.querySelector(".ant-drawer-close")!);
    fireEvent.click(screen.getByText("运行记录"));
    const runRow = screen.getByText("#1").closest("tr")!;
    fireEvent.click(within(runRow).getByText("查看"));
    expect(await screen.findByText("进化运行 #1")).toBeTruthy();
  });
});
