import { expect, it, vi } from "vitest";
import { ApiClient, ApiError } from "../api";

it("uploads raw Word bytes with encoded filename metadata and normal authentication", async () => {
  const request = vi.fn().mockResolvedValue(new Response(JSON.stringify({
    title: "中文.docx", source_ref: "中文.docx", content: "正文",
  }), { status: 200 }));
  vi.stubGlobal("fetch", request);
  const file = new File(["binary"], "中文.docx");
  await new ApiClient("private-token").parseKnowledgeFile(file);
  const [url, options] = request.mock.calls[0];
  expect(url).toBe("/api/v1/knowledge/documents/parse");
  expect(options.body).toBe(file);
  const headers = new Headers(options.headers);
  expect(headers.get("Content-Type")).toBe("application/vnd.openxmlformats-officedocument.wordprocessingml.document");
  expect(headers.get("X-Document-Filename")).toBe(encodeURIComponent("中文.docx"));
  expect(headers.get("Authorization")).toBe("Bearer private-token");
  expect(headers.get("X-GoMate-Request")).toBe("web");
});

it("sends bearer credentials only in headers and encodes resource IDs", async () => {
  const request = vi
    .fn()
    .mockResolvedValue(new Response("[]", { status: 200 }));
  vi.stubGlobal("fetch", request);
  await new ApiClient("private-token").messages("session/a?x=1");
  const [url, options] = request.mock.calls[0];
  expect(url).toBe(
    "/api/v1/conversations/session%2Fa%3Fx%3D1/messages?limit=100",
  );
  expect(url).not.toContain("private-token");
  expect(new Headers(options.headers).get("Authorization")).toBe(
    "Bearer private-token",
  );
});

it("preserves server error codes and keeps provider text out of generic network failures", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          error: {
            code: "IDEMPOTENCY_CONFLICT",
            message: "同一消息标识不能提交不同内容",
          },
        }),
        { status: 409 },
      ),
    ),
  );
  await expect(
    new ApiClient("token").sendMessage("session", "different", "key"),
  ).rejects.toMatchObject({ status: 409, code: "IDEMPOTENCY_CONFLICT" });
  vi.stubGlobal(
    "fetch",
    vi.fn().mockRejectedValue(new Error("INTERNAL_NETWORK_CANARY")),
  );
  await expect(new ApiClient().me()).rejects.toEqual(expect.any(ApiError));
  await expect(new ApiClient().me()).rejects.toMatchObject({
    message: "无法连接服务，请稍后重试。",
  });
});
