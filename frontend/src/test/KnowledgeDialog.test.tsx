import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { ApiError, type ApiClient, type KnowledgeDocument, type KnowledgePreview } from "../api";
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

const wordPreview: KnowledgePreview = { title: "游玩.docx", source_ref: "游玩.docx", content: "正文\n地点\t时间" };

function importApi() {
  return {
    knowledge: vi.fn().mockResolvedValue([]),
    parseKnowledgeFile: vi.fn().mockResolvedValue(wordPreview),
    addKnowledge: vi.fn().mockResolvedValue({ ...document, index_status: "pending" }),
  };
}

function importDialog(api: ReturnType<typeof importApi>, onChanged = vi.fn()) {
  return render(<KnowledgeDialog api={api as unknown as ApiClient} sessionId="session-one" onClose={vi.fn()} onChanged={onChanged} onError={vi.fn()} />);
}

describe("Word import", () => {
  it("previews extracted text, allows editing and saves through ordinary knowledge ingestion", async () => {
    const api = importApi();
    const changed = vi.fn();
    importDialog(api, changed);
    const file = new File(["word bytes"], "游玩.docx");
    await userEvent.upload(screen.getByLabelText("选择文件"), file);
    expect(api.parseKnowledgeFile).toHaveBeenCalledWith(file, expect.any(AbortSignal));
    await waitFor(() => expect(screen.getByLabelText("资料正文")).toHaveValue(wordPreview.content));
    expect(api.addKnowledge).not.toHaveBeenCalled();
    await userEvent.clear(screen.getByLabelText("资料正文"));
    await userEvent.type(screen.getByLabelText("资料正文"), "确认后的正文");
    await userEvent.click(screen.getByRole("button", { name: "加入知识库" }));
    await waitFor(() => expect(api.addKnowledge).toHaveBeenCalledWith({
      title: "游玩.docx", source_ref: "游玩.docx", content: "确认后的正文",
      scope: "session", session_id: "session-one",
    }, expect.any(AbortSignal)));
    expect(changed).toHaveBeenCalledOnce();
  });

  it("shows parser errors and supports selecting the same file again", async () => {
    const api = importApi();
    api.parseKnowledgeFile.mockRejectedValueOnce(new ApiError(400, "DOCUMENT_INVALID", "Word 文件已损坏"));
    importDialog(api);
    const file = new File(["bytes"], "游玩.docx");
    const input = screen.getByLabelText("选择文件");
    await userEvent.upload(input, file);
    expect(await screen.findByText("Word 文件已损坏")).toBeInTheDocument();
    expect(api.addKnowledge).not.toHaveBeenCalled();
    await userEvent.upload(input, file);
    await waitFor(() => expect(screen.getByLabelText("资料正文")).toHaveValue(wordPreview.content));
    expect(api.parseKnowledgeFile).toHaveBeenCalledTimes(2);
  });

  it("rejects oversized Word files and explains legacy DOC conversion", async () => {
    const api = importApi();
    importDialog(api);
    const file = new File(["bytes"], "large.docx");
    Object.defineProperty(file, "size", { value: 5_000_001 });
    await userEvent.upload(screen.getByLabelText("选择文件"), file);
    expect(await screen.findByText("Word 文件不能超过 5 MB。")).toBeInTheDocument();
    await userEvent.setup({ applyAccept: false }).upload(screen.getByLabelText("选择文件"), new File(["old"], "old.doc"));
    expect(await screen.findByText("请先将旧版 Word 文件另存为 .docx 后导入。")).toBeInTheDocument();
    expect(api.parseKnowledgeFile).not.toHaveBeenCalled();
  });

  it("retains local TXT import without a server parse call", async () => {
    const api = importApi();
    importDialog(api);
    const file = new File(["local text"], "notes.txt");
    Object.defineProperty(file, "text", { value: vi.fn().mockResolvedValue("local text") });
    await userEvent.upload(screen.getByLabelText("选择文件"), file);
    expect(await screen.findByDisplayValue("local text")).toBeInTheDocument();
    expect(api.parseKnowledgeFile).not.toHaveBeenCalled();
  });

  it("aborts an in-flight preview when the dialog unmounts", async () => {
    const api = importApi();
    let finish!: (preview: KnowledgePreview) => void;
    api.parseKnowledgeFile.mockImplementation(() => new Promise((resolve) => { finish = resolve; }));
    const view = importDialog(api);
    await userEvent.upload(screen.getByLabelText("选择文件"), new File(["bytes"], "游玩.docx"));
    const signal = api.parseKnowledgeFile.mock.calls[0][1] as AbortSignal;
    view.unmount();
    expect(signal.aborted).toBe(true);
    await act(async () => finish(wordPreview));
    expect(api.addKnowledge).not.toHaveBeenCalled();
  });
});
