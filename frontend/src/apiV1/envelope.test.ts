/** 前端契约测试：v1 信封解析、错误码分支、分页参数（样本形状对标后端 api/models.py）。 */
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  V1ApiError,
  buildQueryBody,
  fetchEnvelope,
  listDatasetsLive,
  loadWorkspaceMultiOverviewV1Live,
  saveRelationsLive,
  toQueryResponse,
  uploadDatasetBatchLive,
  uploadDatasetLive,
} from "./client";

describe("datasets", () => {
  it("解出数据集列表", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonResponse({
      version: "v1", code: "OK", message: "ok",
      data: [{ id: "a1", name: "s.csv", table_name: "ds_s_a1", rows: 5, created_at: "t" }],
      request_id: "req_z",
    })));
    const result = await listDatasetsLive();
    expect(result.data).toHaveLength(1);
    expect(result.data[0].table_name).toBe("ds_s_a1");
  });

  it("上传时用 multipart 并附带 Key", async () => {
    vi.stubGlobal("localStorage", { getItem: () => "dqc_up", setItem: () => {}, removeItem: () => {} });
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({
      version: "v1", code: "OK", message: "ok",
      data: { id: "b2", name: "u.csv", table_name: "ds_u_b2", rows: 3, created_at: "t" },
      request_id: "req_w",
    }));
    vi.stubGlobal("fetch", fetchMock);
    const file = new File(["a,b\n1,2\n"], "u.csv", { type: "text/csv" });
    const result = await uploadDatasetLive(file);
    expect(result.data.id).toBe("b2");
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/v1/datasets");
    expect((init.headers as Record<string, string>)["X-API-Key"]).toBe("dqc_up");
    expect(init.body).toBeInstanceOf(FormData);
  });
});

afterEach(() => vi.unstubAllGlobals());

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), { status, headers: { "Content-Type": "application/json" } });
}

describe("fetchEnvelope", () => {
  it("成功时解出 data", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonResponse({
      version: "v1", code: "OK", message: "ok", data: { a: 1 }, request_id: "req_x",
    })));
    const result = await fetchEnvelope<{ a: number }>("/health");
    expect(result.data).toEqual({ a: 1 });
    expect(result.requestId).toBe("req_x");
  });

  it("错误信封按码抛出", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonResponse({
      version: "v1", code: "SQL_REJECTED", message: "仅允许 SELECT", data: null, request_id: "req_y",
    }, 422)));
    const error = await fetchEnvelope("/query").catch((e) => e);
    expect(error).toBeInstanceOf(V1ApiError);
    expect((error as V1ApiError).code).toBe("SQL_REJECTED");
    expect((error as V1ApiError).requestId).toBe("req_y");
  });

  it("畸形载荷抛 UNKNOWN", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonResponse({ hello: 1 })));
    const error = await fetchEnvelope("/query").catch((e) => e);
    expect((error as V1ApiError).code).toBe("UNKNOWN");
  });

  it("网络失败原样抛出 TypeError", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("fetch failed")));
    const error = await fetchEnvelope("/query").catch((e) => e);
    expect(error).toBeInstanceOf(TypeError);
  });
});

describe("fetchEnvelope 超时与取消（P1-23）", () => {
  /** 挂起的 fetch mock：仅在 signal 中止时以其 reason 拒绝（模拟真实 fetch 的中断行为）。 */
  function hangingFetch(): ReturnType<typeof vi.fn> {
    return vi.fn((_url: string, init?: RequestInit) => new Promise<Response>((_resolve, reject) => {
      init?.signal?.addEventListener("abort", () => reject(init.signal?.reason ?? new DOMException("Aborted", "AbortError")));
    }));
  }

  it("超时映射为 QUERY_TIMEOUT 明确错误", async () => {
    vi.stubGlobal("fetch", hangingFetch());
    const error = await fetchEnvelope("/query", undefined, 20).catch((e) => e);
    expect(error).toBeInstanceOf(V1ApiError);
    expect((error as V1ApiError).code).toBe("QUERY_TIMEOUT");
  });

  it("调用方 AbortController 取消时原样抛出 AbortError（供调用方静默）", async () => {
    vi.stubGlobal("fetch", hangingFetch());
    const controller = new AbortController();
    const pending = fetchEnvelope("/query", { signal: controller.signal }, 60_000);
    controller.abort();
    const error = await pending.catch((e) => e);
    expect((error as Error).name).toBe("AbortError");
  });

  it("正常响应不受默认超时影响", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonResponse({
      version: "v1", code: "OK", message: "ok", data: { ok: true }, request_id: "req_t",
    })));
    const result = await fetchEnvelope<{ ok: boolean }>("/health");
    expect(result.data).toEqual({ ok: true });
  });
});

describe("buildQueryBody", () => {
  it("钳制分页参数", () => {
    expect(buildQueryBody("q", 0, 999)).toEqual({ question: "q", clean_result: true, max_retries: 2, page: 1, page_size: 50 });
  });

  it("默认数据集时省略 dataset 字段", () => {
    expect(buildQueryBody("q", 1, 10)).not.toHaveProperty("dataset");
    expect(buildQueryBody("q", 1, 10, "abc123")).toMatchObject({ dataset: "abc123" });
  });

  it("多表选择时构造 datasets 字段并去重兼容单表", () => {
    expect(buildQueryBody("q", 1, 10, ["orders"])).not.toHaveProperty("dataset");
    expect(buildQueryBody("q", 1, 10, ["orders"])).not.toHaveProperty("datasets");
    expect(buildQueryBody("q", 1, 10, ["ds1"])).toMatchObject({ dataset: "ds1" });
    expect(buildQueryBody("q", 1, 10, ["orders", "ds1", "ds1"])).toMatchObject({
      datasets: ["orders", "ds1"],
    });
  });
});

describe("multi-table client", () => {
  it("批量导入调用 /datasets/import 并解出分组数据集与关系", async () => {
    vi.stubGlobal("localStorage", { getItem: () => "dqc_mt", setItem: () => {}, removeItem: () => {} });
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({
      version: "v1",
      code: "OK",
      message: "ok",
      data: {
        group_id: "grp_1",
        datasets: [{ id: "d1", name: "a.xlsx::users", table_name: "ds_u_1", rows: 5, created_at: "t", group_id: "grp_1" }],
        relations: [],
      },
      request_id: "req_imp",
    }));
    vi.stubGlobal("fetch", fetchMock);
    const file = new File(["pk"], "a.xlsx");
    const res = await uploadDatasetBatchLive(file);
    expect(res.data.group_id).toBe("grp_1");
    expect(fetchMock.mock.calls[0][0]).toContain("/api/v1/datasets/import");
  });

  it("保存表间关联调用 PUT /relations", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({
      version: "v1",
      code: "OK",
      message: "ok",
      data: [
        {
          id: "r1",
          left_dataset_id: "d1",
          left_col: "user_id",
          right_dataset_id: "d2",
          right_col: "user_id",
          cardinality: "N:1",
          source: "manual",
          updated_at: "t",
        },
      ],
      request_id: "req_rel",
    }));
    vi.stubGlobal("fetch", fetchMock);
    const saved = await saveRelationsLive(
      [{ left_dataset_id: "d1", left_col: "user_id", right_dataset_id: "d2", right_col: "user_id", cardinality: "N:1" }],
      ["d1", "d2"],
    );
    expect(saved.data).toHaveLength(1);
    expect(fetchMock.mock.calls[0][1].method).toBe("PUT");
  });

  it("loadWorkspaceMultiOverviewV1Live 汇总多表 schema、relations 与 quality", async () => {
    const fetchMock = vi.fn((url: string) => {
      if (url.includes("/health")) {
        return Promise.resolve(jsonResponse({ version: "v1", code: "OK", message: "ok", data: { status: "ok", database_ready: true, llm_configured: true }, request_id: "r1" }));
      }
      if (url.includes("/workspace/schema")) {
        return Promise.resolve(jsonResponse({
          version: "v1",
          code: "OK",
          message: "ok",
          data: {
            tables: [{ dataset_id: "d1", name: "orders", table_name: "orders", row_count: 10, columns: [{ name: "order_id", type: "INTEGER", is_unique: true }] }],
            relations: [],
            glossary: [],
          },
          request_id: "r2",
        }));
      }
      return Promise.resolve(jsonResponse({
        version: "v1",
        code: "OK",
        message: "ok",
        data: { table_name: "orders", total_rows: 10, total_columns: 1, missing_values: {}, duplicates: 0, column_types: {} },
        request_id: "r3",
      }));
    });
    vi.stubGlobal("fetch", fetchMock);
    const overview = await loadWorkspaceMultiOverviewV1Live(undefined, ["orders", "d2"]);
    expect(overview.workspaceTables).toHaveLength(1);
    expect(overview.schema.table_name).toBe("orders");
  });

  it("toQueryResponse 映射 tables_used 与 fanout_warning", () => {
    const res = toQueryResponse({
      question: "q",
      sql: "SELECT 1",
      columns: ["a"],
      rows: [{ a: 1 }],
      row_count: 1,
      page: 1,
      page_size: 10,
      total_pages: 1,
      truncated: false,
      chart_hint: "table",
      execution_time: 0.1,
      valid: true,
      retries: 0,
      from_cache: false,
      tables_used: ["orders", "users"],
      fanout_warning: "扇出提醒",
    });
    expect(res.tables_used).toEqual(["orders", "users"]);
    expect(res.fanout_warning).toBe("扇出提醒");
  });
});

describe("api key", () => {
  it("localStorage 有 Key 时附带 X-API-Key 请求头", async () => {
    vi.stubGlobal("localStorage", { getItem: () => "dqc_test", setItem: () => {}, removeItem: () => {} });
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({
      version: "v1", code: "OK", message: "ok", data: { a: 1 }, request_id: "req_x",
    }));
    vi.stubGlobal("fetch", fetchMock);
    await fetchEnvelope("/health");
    expect(fetchMock.mock.calls[0][1].headers["X-API-Key"]).toBe("dqc_test");
  });
});
