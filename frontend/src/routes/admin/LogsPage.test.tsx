import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderWithProviders } from "../../test/render";
import {
  listConversationUsage,
  listLogs,
  listUserUsage,
  type OperationalLogItem,
  type OperationalLogPage,
} from "../../api/admin";
import { LogsPage } from "./LogsPage";

vi.mock("../../api/admin", () => ({
  listConversationUsage: vi.fn(),
  listLogs: vi.fn(),
  listUserUsage: vi.fn(),
}));

const mockedListLogs = listLogs as unknown as ReturnType<typeof vi.fn>;
const mockedListConversationUsage =
  listConversationUsage as unknown as ReturnType<typeof vi.fn>;
const mockedListUserUsage =
  listUserUsage as unknown as ReturnType<typeof vi.fn>;

function logItem(
  overrides: Partial<OperationalLogItem> = {},
): OperationalLogItem {
  return {
    run_id: 101,
    conversation_id: 22,
    user_id: 7,
    intent: "knowledge",
    tool_name: "knowledge",
    retrieval_result: "hit",
    source_count: 1,
    sources: [
      {
        title: "HUAWEI Pura 70 用户指南",
        page_start: 6,
        page_end: 8,
      },
    ],
    after_sale_status: "has_records",
    threshold_applied: true,
    threshold_amount: "620.00",
    threshold_limit: "500.00",
    threshold_exceeded: true,
    has_handoff: true,
    handoff_reason: "threshold_exceeded",
    run_status: "handoff",
    usage_calls: null,
    usage_input_tokens: null,
    usage_output_tokens: null,
    usage_cost_micros: null,
    usage_unpriced_calls: null,
    created_at: "2026-11-18T08:30:00Z",
    ...overrides,
  };
}

function page(
  overrides: Partial<OperationalLogPage> = {},
): OperationalLogPage {
  return {
    items: [logItem()],
    total: 1,
    limit: 20,
    offset: 0,
    ...overrides,
  };
}

beforeEach(() => {
  vi.clearAllMocks();
  mockedListLogs.mockResolvedValue(page());
  mockedListConversationUsage.mockResolvedValue([]);
  mockedListUserUsage.mockResolvedValue([]);
});

describe("LogsPage", () => {
  it("renders safe operational facts and source traceability", async () => {
    renderWithProviders(<LogsPage />);

    expect(
      screen.getByRole("heading", { name: "运行日志" }),
    ).toBeInTheDocument();
    const retrievalBadge = await screen.findByText("检索命中", {
      selector: "span.logs-retrieval-hit",
    });
    expect(retrievalBadge).toBeInTheDocument();
    const row = retrievalBadge.closest("tr");
    if (row === null) {
      throw new Error("retrieval badge is not inside a log row");
    }
    expect(row).toHaveTextContent(
      "HUAWEI Pura 70 用户指南 · 第 6-8 页",
    );
    expect(row).toHaveTextContent("知识检索");
    expect(row).toHaveTextContent("售后：有记录");
    expect(row).toHaveTextContent("620.00 / 500.00");
    expect(
      within(row).getByText("阈值超限", {
        selector: "span.logs-threshold-exceeded",
      }),
    ).toBeInTheDocument();
    expect(
      within(row).getByText("转人工", {
        selector: "span.logs-status-handoff",
      }),
    ).toBeInTheDocument();
    expect(row).toHaveTextContent("user #7");
    expect(row).toHaveTextContent("conversation #22");
    expect(mockedListLogs).toHaveBeenCalledWith({
      limit: 20,
      offset: 0,
    });
  });

  it("submits every operational and time-range filter", async () => {
    renderWithProviders(<LogsPage />);
    await screen.findByText("知识检索");

    await userEvent.selectOptions(screen.getByLabelText("意图"), "knowledge");
    await userEvent.selectOptions(
      screen.getByLabelText("工具调用"),
      "knowledge",
    );
    await userEvent.selectOptions(
      screen.getByLabelText("检索结果"),
      "empty",
    );
    await userEvent.selectOptions(
      screen.getByLabelText("售后状态"),
      "query_error",
    );
    await userEvent.selectOptions(
      screen.getByLabelText("阈值已应用"),
      "false",
    );
    await userEvent.selectOptions(
      screen.getByLabelText("阈值超限"),
      "true",
    );
    await userEvent.selectOptions(
      screen.getByLabelText("人工转接"),
      "false",
    );
    await userEvent.selectOptions(
      screen.getByLabelText("运行状态"),
      "failed",
    );
    await userEvent.type(screen.getByLabelText("用户 ID"), "7");
    await userEvent.type(screen.getByLabelText("会话 ID"), "22");
    fireEvent.change(screen.getByLabelText("开始时间"), {
      target: { value: "2026-11-18T08:00" },
    });
    fireEvent.change(screen.getByLabelText("结束时间"), {
      target: { value: "2026-11-18T09:00" },
    });

    await userEvent.click(screen.getByRole("button", { name: "查询" }));

    await waitFor(() =>
      expect(mockedListLogs).toHaveBeenLastCalledWith({
        intent: "knowledge",
        tool_name: "knowledge",
        retrieval_result: "empty",
        after_sale_status: "query_error",
        threshold_applied: false,
        threshold_exceeded: true,
        has_handoff: false,
        run_status: "failed",
        user_id: 7,
        conversation_id: 22,
        start_at: expect.stringContaining("2026-11-18T"),
        end_at: expect.stringContaining("2026-11-18T"),
        limit: 20,
        offset: 0,
      }),
    );
  });

  it("pages through filtered results without dropping the active filters", async () => {
    mockedListLogs.mockImplementation((query: { offset?: number }) =>
      Promise.resolve(
        page({
          items: [logItem({ run_id: 102 })],
          total: 45,
          offset: query.offset ?? 0,
        }),
      ),
    );
    renderWithProviders(<LogsPage />);
    await screen.findByText("知识检索");

    await userEvent.selectOptions(screen.getByLabelText("意图"), "knowledge");
    await userEvent.click(screen.getByRole("button", { name: "查询" }));
    await userEvent.click(
      await screen.findByRole("button", { name: "下一页" }),
    );

    await waitFor(() =>
      expect(mockedListLogs).toHaveBeenLastCalledWith({
        intent: "knowledge",
        limit: 20,
        offset: 20,
      }),
    );
    expect(screen.getByText("21-40 / 45")).toBeInTheDocument();
  });

  it("shows a stable empty state after filtering", async () => {
    mockedListLogs.mockResolvedValue(page({ items: [], total: 0 }));

    renderWithProviders(<LogsPage />);

    expect(
      await screen.findByText("没有符合条件的运行日志"),
    ).toBeInTheDocument();
  });

  it("shows a safe error state without exposing transport details", async () => {
    mockedListLogs.mockRejectedValue(
      new Error("postgresql://secret-connection"),
    );

    renderWithProviders(<LogsPage />);

    expect(await screen.findByText("运行日志加载失败")).toBeInTheDocument();
    expect(
      screen.queryByText(/secret-connection/),
    ).not.toBeInTheDocument();
  });

  it("renders priced, unpriced, and absent per-run costs", async () => {
    mockedListLogs.mockResolvedValue(
      page({
        items: [
          logItem({
            run_id: 201,
            usage_calls: 3,
            usage_input_tokens: 380,
            usage_output_tokens: 35,
            usage_cost_micros: 1600,
            usage_unpriced_calls: 1,
          }),
          logItem({
            run_id: 202,
            usage_calls: 1,
            usage_input_tokens: 100,
            usage_output_tokens: 10,
            usage_cost_micros: 1600,
            usage_unpriced_calls: 0,
          }),
          logItem({ run_id: 203 }),
        ],
        total: 3,
      }),
    );

    renderWithProviders(<LogsPage />);

    const marked = await screen.findByText("0.0016 元*");
    expect(marked).toHaveAttribute("title", "含 1 次未定价调用");
    expect(screen.getByText("0.0016 元")).toBeInTheDocument();
    expect(screen.getByText("—")).toBeInTheDocument();
  });

  it("opens total consumption and renders usage rows", async () => {
    mockedListConversationUsage.mockResolvedValue([
      {
        conversation_id: 11,
        calls: 2,
        input_tokens: 100,
        output_tokens: 10,
        cost_micros: 1600,
        missing_calls: 0,
        unpriced_calls: 0,
      },
    ]);
    renderWithProviders(<LogsPage />);
    await screen.findByText("知识检索");

    await userEvent.click(screen.getByRole("button", { name: "总消耗" }));

    const conversation = await screen.findByText("conversation #11");
    const row = conversation.closest("tr");
    if (row === null) {
      throw new Error("usage conversation is not inside a table row");
    }
    expect(within(row).getByText("0.0016")).toBeInTheDocument();
    expect(mockedListConversationUsage).toHaveBeenCalledWith({
      start_at: expect.any(String),
      end_at: expect.any(String),
    });
  });

  it("switches to the per-user view without losing the date range", async () => {
    mockedListUserUsage.mockResolvedValue([
      {
        user_id: 7,
        username: "demo-user",
        calls: 4,
        input_tokens: 300,
        output_tokens: 30,
        cost_micros: 2500,
        missing_calls: 0,
        unpriced_calls: 2,
      },
    ]);
    renderWithProviders(<LogsPage />);
    await screen.findByText("知识检索");
    await userEvent.click(screen.getByRole("button", { name: "总消耗" }));

    const conversationTab = screen.getByRole("tab", { name: "按会话" });
    const userTab = screen.getByRole("tab", { name: "按用户" });
    expect(conversationTab).toHaveAttribute("aria-selected", "true");
    expect(userTab).toHaveAttribute("aria-selected", "false");

    await userEvent.click(userTab);

    const user = await screen.findByText("demo-user", { selector: "td" });
    const row = user.closest("tr");
    if (row === null) {
      throw new Error("usage user is not inside a table row");
    }
    expect(within(row).getByText("0.0025")).toBeInTheDocument();
    expect(within(row).getByText("2")).toBeInTheDocument();
    expect(userTab).toHaveAttribute("aria-selected", "true");
    expect(mockedListUserUsage).toHaveBeenCalledWith({
      start_at: expect.any(String),
      end_at: expect.any(String),
    });
  });

  it("shows the per-user empty state", async () => {
    mockedListUserUsage.mockResolvedValue([]);
    renderWithProviders(<LogsPage />);
    await screen.findByText("知识检索");
    await userEvent.click(screen.getByRole("button", { name: "总消耗" }));
    await userEvent.click(screen.getByRole("tab", { name: "按用户" }));

    await waitFor(() => expect(mockedListUserUsage).toHaveBeenCalledTimes(1));
    expect(
      await screen.findByText("该时间段没有用量记录"),
    ).toBeInTheDocument();
  });

  it("requests the usage endpoint again when the date range changes", async () => {
    renderWithProviders(<LogsPage />);
    await screen.findByText("知识检索");
    await userEvent.click(screen.getByRole("button", { name: "总消耗" }));
    await waitFor(() =>
      expect(mockedListConversationUsage).toHaveBeenCalledTimes(1),
    );
    const first = mockedListConversationUsage.mock.calls[0][0];

    fireEvent.change(screen.getByLabelText("开始日期"), {
      target: { value: "2026-11-01" },
    });
    fireEvent.change(screen.getByLabelText("结束日期"), {
      target: { value: "2026-11-02" },
    });

    await waitFor(() =>
      expect(mockedListConversationUsage.mock.calls.length).toBeGreaterThan(
        1,
      ),
    );
    const last =
      mockedListConversationUsage.mock.calls[
        mockedListConversationUsage.mock.calls.length - 1
      ][0];
    expect(last.start_at).not.toBe(first.start_at);
    expect(last.end_at).not.toBe(first.end_at);
  });

  it("sums every usage column in the total row", async () => {
    mockedListConversationUsage.mockResolvedValue([
      {
        conversation_id: 11,
        calls: 2,
        input_tokens: 100,
        output_tokens: 10,
        cost_micros: 1600,
        missing_calls: 0,
        unpriced_calls: 0,
      },
      {
        conversation_id: 12,
        calls: 3,
        input_tokens: 200,
        output_tokens: 20,
        cost_micros: 2500,
        missing_calls: 0,
        unpriced_calls: 1,
      },
    ]);
    renderWithProviders(<LogsPage />);
    await screen.findByText("知识检索");
    await userEvent.click(screen.getByRole("button", { name: "总消耗" }));

    const totalText = await screen.findByText("合计");
    const totalRow = totalText.closest("tr");
    if (totalRow === null) {
      throw new Error("total row is missing");
    }
    expect(within(totalRow).getByText("5")).toBeInTheDocument();
    expect(within(totalRow).getByText("300")).toBeInTheDocument();
    expect(within(totalRow).getByText("30")).toBeInTheDocument();
    expect(within(totalRow).getByText("0.0041")).toBeInTheDocument();
    expect(within(totalRow).getByText("1")).toBeInTheDocument();
  });

  it("shows the usage empty state", async () => {
    mockedListConversationUsage.mockResolvedValue([]);
    renderWithProviders(<LogsPage />);
    await screen.findByText("知识检索");
    await userEvent.click(screen.getByRole("button", { name: "总消耗" }));

    expect(
      await screen.findByText("该时间段没有用量记录"),
    ).toBeInTheDocument();
  });
});
