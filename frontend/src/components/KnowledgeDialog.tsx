import { useEffect, useRef, useState, type FormEvent } from "react";
import { ApiClient, ApiError, errorMessage, type KnowledgeDocument } from "../api";
import { Dialog } from "./Dialog";

export function KnowledgeDialog({ api, sessionId, onClose, onChanged, onError }: {
  api: ApiClient;
  sessionId: string | null;
  onClose: () => void;
  onChanged: () => void;
  onError: (error: unknown) => void;
}) {
  const [documents, setDocuments] = useState<KnowledgeDocument[]>([]);
  const [title, setTitle] = useState("");
  const [source, setSource] = useState("");
  const [content, setContent] = useState("");
  const [scope, setScope] = useState<"session" | "user">(sessionId ? "session" : "user");
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const [notice, setNotice] = useState("");
  const [deleting, setDeleting] = useState<string | null>(null);
  const controller = useRef(new AbortController());
  const fileController = useRef<AbortController | null>(null);
  const indexing = documents.some((item) => item.index_status === "pending" || item.index_status === "running");
  useEffect(() => {
    const abort = new AbortController();
    controller.current = abort;
    api.knowledge(sessionId, abort.signal).then((items) => {
      if (!abort.signal.aborted) setDocuments(items);
    }).catch((error) => {
      if (!abort.signal.aborted) { setNotice(errorMessage(error)); onError(error); }
    }).finally(() => { if (!abort.signal.aborted) setLoading(false); });
    return () => { abort.abort(); fileController.current?.abort(); };
  }, [api, sessionId, onError]);
  useEffect(() => {
    if (!indexing) return;
    const abort = new AbortController();
    const timer = window.setInterval(() => {
      api.knowledge(sessionId, abort.signal).then((items) => {
        if (!abort.signal.aborted) setDocuments(items);
      }).catch((error) => { if (!abort.signal.aborted) onError(error); });
    }, 3000);
    return () => { abort.abort(); window.clearInterval(timer); };
  }, [api, sessionId, indexing, onError]);

  async function readFile(file: File, input: HTMLInputElement) {
    const isWord = /\.docx$/i.test(file.name);
    if (!isWord && !/\.(txt|md|markdown)$/i.test(file.name)) {
      setNotice(/\.doc$/i.test(file.name)
        ? "请先将旧版 Word 文件另存为 .docx 后导入。"
        : "请选择 DOCX、TXT 或 Markdown 文件。");
      input.value = "";
      return;
    }
    if (file.size > (isWord ? 5_000_000 : 300_000)) {
      setNotice(isWord ? "Word 文件不能超过 5 MB。" : "文本文件不能超过 300 KB。");
      input.value = "";
      return;
    }
    fileController.current?.abort();
    const abort = new AbortController();
    fileController.current = abort;
    const signal = AbortSignal.any([controller.current.signal, abort.signal]);
    setBusy(true);
    setNotice("");
    try {
      const preview = isWord ? await api.parseKnowledgeFile(file, signal) : {
        title: file.name.slice(0, 200), source_ref: file.name, content: await file.text(),
      };
      if (signal.aborted) return;
      if (preview.content.length > 100_000) {
        setNotice("资料正文最多 100000 字符。");
        return;
      }
      setTitle(preview.title);
      setSource(preview.source_ref);
      setContent(preview.content);
      if (isWord) setNotice("已读取 Word 正文，请检查后加入知识库。");
    } catch (error) {
      if (!signal.aborted) {
        setNotice(error instanceof ApiError ? errorMessage(error) : "文件读取失败，请重新选择。");
        if (error instanceof ApiError) onError(error);
      }
    } finally {
      input.value = "";
      if (!signal.aborted) setBusy(false);
    }
  }

  async function prepare(id: string) {
    const signal = controller.current.signal;
    setBusy(true);
    try {
      const result = await api.indexKnowledge(id, signal);
      if (signal.aborted) return;
      setDocuments((items) => items.map((item) => item.id === id ? { ...item, index_status: result.index_status } : item));
      setNotice("资料已开始处理，完成后可用于语义检索。");
    } catch (error) {
      if (!signal.aborted) { setNotice(errorMessage(error)); onError(error); }
    } finally { if (!signal.aborted) setBusy(false); }
  }

  async function add(event: FormEvent) {
    event.preventDefault();
    if (busy || !content.trim()) return;
    const signal = controller.current.signal;
    setBusy(true);
    setNotice("");
    try {
      const item = await api.addKnowledge({
        title: title.trim(), source_ref: source.trim(), content,
        scope, session_id: scope === "session" ? sessionId : null,
      }, signal);
      if (signal.aborted) return;
      setDocuments((items) => [item, ...items]);
      setTitle(""); setSource(""); setContent("");
      setNotice("资料已加入，可在后续对话中检索。");
      onChanged();
    } catch (error) {
      if (!signal.aborted) { setNotice(errorMessage(error)); onError(error); }
    } finally { if (!signal.aborted) setBusy(false); }
  }
  async function remove(id: string) {
    const signal = controller.current.signal;
    setBusy(true);
    try {
      await api.deleteKnowledge(id, signal);
      if (signal.aborted) return;
      setDocuments((items) => items.filter((item) => item.id !== id));
      setDeleting(null);
      setNotice("资料已删除，不再参与检索。");
      onChanged();
    } catch (error) {
      if (!signal.aborted) { setNotice(errorMessage(error)); onError(error); }
    } finally { if (!signal.aborted) setBusy(false); }
  }
  return (
    <Dialog title="知识库" onClose={onClose} busy={busy} className="knowledge-dialog">
      <form className="knowledge-form" onSubmit={add}>
        <label>选择文件
          <input type="file" accept=".docx,.txt,.md,.markdown,application/vnd.openxmlformats-officedocument.wordprocessingml.document,text/plain,text/markdown" disabled={busy} onChange={(event) => {
            const file = event.target.files?.[0];
            if (file) void readFile(file, event.currentTarget);
          }} />
        </label>
        <p className="muted">Word 文件最多 5 MB，文本文件最多 300 KB。导入正文和表格，图片、页眉页脚及批注不导入。</p>
        <label>资料名称<input required value={title} maxLength={200} onChange={(event) => setTitle(event.target.value)} disabled={busy} /></label>
        <label>来源说明<input value={source} maxLength={512} placeholder="例如：周末笔记.md（用户提供的来源名称）" onChange={(event) => setSource(event.target.value)} disabled={busy} /></label>
        <label>可见范围<select value={scope} onChange={(event) => setScope(event.target.value as "session" | "user")} disabled={busy}>
          <option value="session" disabled={!sessionId}>仅当前会话</option>
          <option value="user">我的所有会话</option>
        </select></label>
        <label>资料正文<textarea required value={content} maxLength={100000} rows={5} onChange={(event) => setContent(event.target.value)} disabled={busy} /></label>
        <button className="button primary" type="submit" disabled={busy || !title.trim() || !content.trim()}>{busy ? "处理中…" : "加入知识库"}</button>
      </form>
      {notice && <p role="status">{notice}</p>}
      <h3>可检索资料</h3>
      {loading ? <p>正在读取资料…</p> : !documents.length ? <p className="muted">暂无资料。不添加资料也可以进行文字聊天。</p> : (
        <ul className="knowledge-list">{documents.map((item) => <li key={item.id}>
          <strong>{item.title}</strong>
          <small>{item.scope === "session" ? "当前会话" : "用户知识库"} · {item.chunk_count} 个片段 · 版本 {item.document_version}</small>
          {item.index_status === "ready" && <small>语义检索可用</small>}
          {(item.index_status === "pending" || item.index_status === "running") && <small>资料处理中，关键词检索仍可使用</small>}
          {(item.index_status === "not_indexed" || item.index_status === "failed") && <button className="text-button" disabled={busy} onClick={() => void prepare(item.id)}>
            {item.index_status === "failed" ? "重新处理资料" : "准备语义检索"}
          </button>}
          {deleting === item.id ? <div className="dialog-actions">
            <button className="button secondary" disabled={busy} onClick={() => setDeleting(null)}>保留资料</button>
            <button className="button danger" disabled={busy} onClick={() => void remove(item.id)}>确认删除资料</button>
          </div> : <button className="text-button" disabled={busy} aria-label={`删除资料：${item.title}`} onClick={() => setDeleting(item.id)}>删除</button>}
        </li>)}</ul>
      )}
    </Dialog>
  );
}
