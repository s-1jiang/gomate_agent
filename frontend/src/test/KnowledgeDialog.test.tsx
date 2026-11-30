import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { type ApiClient, type KnowledgeDocument } from "../api";
import { KnowledgeDialog } from "../components/KnowledgeDialog";

const document: KnowledgeDocument = {
  id: "document-one", title: "阅读笔记", source_ref: "notes.md", scope: "session",
  session_id: "session-one", document_version: 1, content_hash: "hash", chunk_count: 2,
  created_at: "2026-11-30T00:00:00Z", index_status: "not_indexed",
};

describe("knowledge semantic indexing", () => {
  it("requests indexing for the selected document and shows pending state", async () => {
    const api = {
      knowledge: vi.fn().mockResolvedValue([document]),
      indexKnowledge: vi.fn().mockResolvedValue({ document_id: document.id, index_status: "pending" }),
    } as unknown as ApiClient;
    render(<KnowledgeDialog api={api} sessionId="session-one" onClose={vi.fn()} onChanged={vi.fn()} onError={vi.fn()} />);
    await userEvent.click(await screen.findByRole("button", { name: "准备语义检索" }));
    await waitFor(() => expect(api.indexKnowledge).toHaveBeenCalledWith(document.id, expect.any(AbortSignal)));
    expect(await screen.findByText("资料处理中，关键词检索仍可使用")).toBeInTheDocument();
  });

  it("keeps ordinary documents usable when semantic indexing is not configured", async () => {
    const api = { knowledge: vi.fn().mockResolvedValue([{ ...document, index_status: "disabled" }]) } as unknown as ApiClient;
    render(<KnowledgeDialog api={api} sessionId="session-one" onClose={vi.fn()} onChanged={vi.fn()} onError={vi.fn()} />);
    expect(await screen.findByText(document.title)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "准备语义检索" })).not.toBeInTheDocument();
  });
});
