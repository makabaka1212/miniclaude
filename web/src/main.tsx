import { useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import {
  Activity,
  ReviewBody,
  type Review,
  ToolCards,
  NodeChecks,
  subscribe,
  timeline,
  terminal,
  type Trace,
} from "./timeline";
import "./style.css";

type Template = { id: string; name: string; prompt: string; summary: string };
type Session = { template: string; sid: string; title: string; status: string };
type Usage = {
  calls: number;
  pending: number;
  input_tokens: number;
  cache_read_input_tokens: number;
  output_tokens: number;
};
type Run = {
  recovery?: string;
  rid: string;
  question: string;
  answer: string;
  status: string;
  usage?: Usage;
};
type Pending = Review & {
  aid: string;
  tool: string;
  tool_use_id: string;
  expires: number;
};
type Batch = {
  server_time: number;
  events: Trace[];
  done: boolean;
  pending: Pending | null;
  usage: Usage;
};
type Request = { client_msg_id: string; content: string };
const paths = {
  plus: "M12 5v14M5 12h14",
  chat: "M4 5h16v12H9l-5 4z",
  folder: "M3 6h7l2 2h9v11H3z",
  file: "M6 3h8l4 4v14H6zM14 3v5h4M9 12h6M9 16h4",
  up: "M12 19V5m-6 6 6-6 6 6",
  arrow: "M5 12h14m-6-6 6 6-6 6",
  check: "m5 12 4 4L19 6",
  close: "m6 6 12 12M6 18 18 6",
  panels: "M3 4h18v16H3zM9 4v16",
  pulse: "M2 12h5l3-8 4 16 3-8h5",
  lock: "M5 10h14v11H5zM8 10V7a4 4 0 0 1 8 0v3M12 14v3",
  list: "M4 6h1m4 0h11M4 12h1m4 0h11M4 18h1m4 0h11",
  terminal: "m5 6 6 6-6 6m8 0h6",
};
function Icon({ i }: { i: keyof typeof paths }) {
  return (
    <svg
      aria-hidden="true"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.7"
      strokeLinecap="round"
      strokeLinejoin="round"
    >
      <path d={paths[i]} />
    </svg>
  );
}
function Mark() {
  return (
    <svg className="mark" viewBox="0 0 40 40" fill="none" aria-hidden="true">
      {Array.from({ length: 10 }, (_, i) => (
        <path
          key={i}
          transform={`rotate(${36 * i} 20 20)`}
          d="M20 4v9"
          stroke="currentColor"
          strokeWidth="4.6"
          strokeLinecap="round"
        />
      ))}
    </svg>
  );
}

const errors: Record<string, string> = {
  RECOVERY_PENDING: "正在核对上次运行的沙箱，输入已保留。请稍后重试。",
  SESSION_EXPIRED: "此会话已过期，请刷新列表或新建会话。",
  NOT_FOUND: "记录已清理或不可访问，请刷新列表。",
  LOGIN_REQUIRED: "访客凭证已过期，请刷新页面。",
  WORKSPACE_UNAVAILABLE: "创建工作区失败，请稍后重试。",
  WORKSPACE_QUOTA: "当前工作区容量不足，无法创建示例。",
  SITE_QUOTA: "全站存储空间不足，已有项目仍可读取。",
  INVALID_TEMPLATE: "示例已不可用，请刷新后重试。",
  SESSION_BUSY: "已有一轮任务在运行。",
  GLOBAL_BUSY: "服务器繁忙，输入已保留。请稍后手动重试。",
  REQUEST_CONFLICT: "这条消息已提交过，修改内容后请重新发送。",
  APPROVAL_EXPIRED: "审批已处理或过期。",
  APPROVAL_STALE: "审批期间文件发生了变化。请重新核对最新差异。",
};
async function api(url: string, body?: object) {
  const response = await fetch(
    "/api" + url,
    body
      ? {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-Mini-Request": "web",
          },
          body: JSON.stringify(body),
        }
      : {},
  );
  const result = await response.json();
  if (!response.ok)
    throw new Error(errors[result.detail] ?? "请求未完成，请稍后重试。");
  return result;
}

const sandboxLabels: Record<string, string> = {
  recovering: "正在清理上次运行",
  unavailable: "未配置",
  stopped: "已停止",
  starting: "启动中",
  running: "执行中",
  ready: "就绪",
  idle: "空闲",
  stopping: "停止中",
  stop_failed: "停止失败",
};

const recoveryLabels: Record<string, string> = {
  waiting: "本轮在等待审批时中断。原审批已失效，待审批操作未执行。",
  completed: "本轮回答中断。已有操作完成，请核对执行记录和当前文件后再继续。",
  uncertain:
    "本轮中断，部分操作结果待核对。请先检查当前工作区，系统不会自动重试。",
  interrupted: "本轮已中断。可查看已记录的执行过程，继续追问。",
};

function SandboxStatus({ sid, busy }: { sid: string; busy: boolean }) {
  const [state, setState] = useState("");
  useEffect(() => {
    let closed = false;
    let timer = 0;
    async function refresh() {
      let next = "";
      try {
        next = (await api("/sessions/" + sid + "/sandbox")).state;
      } catch {
        next = "unknown";
      }
      if (closed) return;
      setState(next);
      timer = window.setTimeout(
        refresh,
        busy ? 350 : next === "idle" ? 5000 : 15000,
      );
    }
    void refresh();
    return () => {
      closed = true;
      clearTimeout(timer);
    };
  }, [sid, busy]);
  return (
    <span className="flag" role="status">
      沙箱 · {sandboxLabels[state] ?? "连接中"}
    </span>
  );
}

function UsageDetails({ usage, busy }: { usage?: Usage; busy: boolean }) {
  if (!usage?.calls) return null;
  return (
    <details className="usage">
      <summary>本轮模型调用 {usage.calls} 次 · 查看用量</summary>
      {usage.calls > usage.pending && (
        <div>
          输入 {usage.input_tokens.toLocaleString()} Token （含缓存命中{" "}
          {usage.cache_read_input_tokens.toLocaleString()}） · 输出{" "}
          {usage.output_tokens.toLocaleString()} Token
        </div>
      )}
      {usage.pending > 0 && (
        <div>
          {usage.pending} 次{busy ? "尚未收到回执" : "用量待核对"}，未计入合计
        </div>
      )}
    </details>
  );
}

type View = {
  path: string;
  kind: "text" | "binary" | "directory";
  entries: { name: string; directory: boolean }[];
  content?: string;
  size?: number;
  truncated?: boolean;
};

function Files({ sid }: { sid: string }) {
  const [directory, setDirectory] = useState<View>();
  const [file, setFile] = useState<View>();
  const [failed, setFailed] = useState(false);
  const ref = useRef<HTMLDialogElement>(null);
  const request = useRef(0);
  async function read(path: string, passive = false) {
    const id = ++request.current;
    setFailed(false);
    try {
      const view: View = await api(
        "/sessions/" +
          sid +
          "/files?path=" +
          encodeURIComponent(path) +
          (passive ? "&passive=true" : ""),
      );
      if (request.current !== id) return;
      if (view.kind === "directory") setDirectory(view);
      else setFile(view);
    } catch {
      if (request.current === id) setFailed(true);
    }
  }
  useEffect(() => {
    void read(".", true);
  }, [sid]);
  useEffect(() => {
    if (file) ref.current?.showModal();
  }, [file]);
  const path = directory?.path || ".";
  return (
    <div className="files">
      <h3>
        <Icon i="folder" />
        当前文件
        <button onClick={() => void read(path)}>刷新</button>
      </h3>
      {path !== "." && (
        <button
          className="parent"
          onClick={() =>
            void read(path.split("/").slice(0, -1).join("/") || ".")
          }
        >
          ↑ {path}
        </button>
      )}
      {failed && <p role="alert">无法读取此路径，请刷新目录。</p>}
      {directory?.entries.length === 0 && <p className="hint">工作区为空</p>}
      {directory?.entries.map(({ name, directory }) => (
        <button
          key={name}
          className="source"
          onClick={() => void read(path === "." ? name : path + "/" + name)}
        >
          <Icon i={directory ? "folder" : "file"} />
          {name}
        </button>
      ))}
      {directory?.truncated && <p className="hint">目录过长，列表已截断。</p>}
      <dialog
        ref={ref}
        onClose={() => setFile(undefined)}
        aria-label="只读文件"
      >
        <div className="file-head">
          <strong>{file?.path}</strong>
          <button onClick={() => ref.current?.close()} aria-label="关闭文件">
            <Icon i="close" />
          </button>
        </div>
        <small>
          当前版本 · 只读 · {file?.size} 字节
          {file?.truncated && " · 已截断，仅显示开头 32 KiB"}
        </small>
        {file?.kind === "text" ? (
          <pre>{file.content}</pre>
        ) : (
          <p>二进制文件，无法预览。</p>
        )}
      </dialog>
    </div>
  );
}

const decisions = [
  ["allow_once", "仅允许本次", "Y"],
  ["always_allow", "本会话始终允许", "A"],
  ["deny_once", "仅拒绝本次", "N"],
  ["always_deny", "本会话始终拒绝", "D"],
] as const;

function ApprovalCard({
  item,
  decide,
  disabled,
  remaining,
}: {
  item: Pending;
  decide: (decision: string) => void;
  disabled: boolean;
  remaining: number;
}) {
  const composing = useRef(false);
  return (
    <div
      className="approval"
      role="group"
      aria-label="工具审批"
      tabIndex={0}
      onCompositionStart={() => {
        composing.current = true;
      }}
      onCompositionEnd={() => {
        composing.current = false;
      }}
      onKeyDown={(e) => {
        if (
          disabled ||
          !remaining ||
          e.repeat ||
          e.altKey ||
          e.ctrlKey ||
          e.metaKey ||
          e.nativeEvent.isComposing ||
          composing.current ||
          e.keyCode === 229 ||
          !e.currentTarget.contains(document.activeElement)
        )
          return;
        const choice = decisions.find(
          ([, , key], index) =>
            key === e.key.toUpperCase() || String(index + 1) === e.key,
        );
        if (!choice) return;
        e.preventDefault();
        decide(choice[0]);
      }}
    >
      <strong>
        <Icon i="lock" />
        {item.tool === "bash" ? (
          "允许执行 Bash 命令吗？"
        ) : (
          <>
            {item.tool === "write_file"
              ? item.create
                ? "允许创建"
                : "允许修改"
              : "允许检查"}{" "}
            {item.path} 吗？
          </>
        )}
      </strong>
      <p>
        {item.tool} · {item.scope}
      </p>
      <ReviewBody item={item} />
      <div>
        {decisions.map(([value, label, key], index) => (
          <button
            key={value}
            aria-label={label}
            disabled={disabled || !remaining}
            className={index === 0 ? "allow" : ""}
            onClick={() => decide(value)}
          >
            {label}
            <kbd>
              {key} / {index + 1}
            </kbd>
          </button>
        ))}
      </div>
      <small>
        “始终”仅限本会话的此工具 · 聚焦卡片可用快捷键 · {remaining}{" "}
        秒后自动拒绝本次
      </small>
    </div>
  );
}

function App() {
  const [model, setModel] = useState<{ mode: string; model: string } | null>(
    null,
  );
  const [templates, setTemplates] = useState<Template[]>([]);
  const [sessions, setSessions] = useState<Session[]>([]);
  const [sid, setSid] = useState("");
  const [runs, setRuns] = useState<Run[]>([]);
  const [liveUsage, setLiveUsage] = useState<{ rid: string; usage: Usage }>();
  const [traces, setTraces] = useState<Record<string, Trace[]>>({});
  const [focused, setFocused] = useState("");
  const [paused, setPaused] = useState(false);
  const follow = useRef(true);
  const [pending, setPending] = useState<Pending | null>(null);
  const [draft, setDraft] = useState("");
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);
  const [approvalBusy, setApprovalBusy] = useState(false);
  const [link, setLink] = useState("连接中");
  const [drawer, setDrawer] = useState("");
  const [now, setNow] = useState(performance.now());
  const deadline = useRef(0);
  const log = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);
  const selection = useRef("");
  const drafts = useRef(new Map<string, string>());
  const retries = useRef(new Map<string, Request>());
  const last = runs.at(-1);
  const current = sessions.find((s) => s.sid === sid);
  const template = templates.find((t) => t.id === current?.template);
  const followText =
    template?.id === "node"
      ? "请复用已安装的依赖，重新运行 npm test 和 npm run build，核对产物。"
      : template?.id === "cart"
        ? "刚才的修复依据是什么？请对比两次测试结果。"
        : "把刚才的启动步骤压缩为三行";
  const busy = last?.status === "running";
  const selected = runs.find((run) => run.rid === focused) ?? last;
  const previous = selected && selected.rid !== last?.rid ? selected.rid : "";
  const events = (last && traces[last.rid]) || [];
  const text = timeline(events).text;
  const denied = events.some((e) => e.type === "permission.denied");
  const notice = (e: unknown) =>
    setError(e instanceof Error ? e.message : "连接失败，请刷新后重试。");

  function edit(value: string) {
    drafts.current.set(sid, value);
    setDraft(value);
  }
  function choose() {
    selection.current = "";
    setSid("");
    setDraft("");
    setRuns([]);
    setTraces({});
    setFocused("");
    track(true);
    setPending(null);
    setDrawer("");
    setError("");
  }
  async function create(id: string) {
    if (saving) return;
    setSaving(true);
    try {
      const { session_id } = await api("/sessions", { template: id });
      const entry = { sid: session_id, title: "", status: "", template: id };
      setSessions((old) => [entry, ...old]);
      await select(entry, templates);
    } catch (e) {
      notice(e);
    } finally {
      setSaving(false);
    }
  }
  async function select(session: Session, choices = templates, active = false) {
    const id = session.sid;
    selection.current = id;
    setDrawer("");
    setError("");
    setSid("");
    setRuns([]);
    setTraces({});
    setFocused("");
    track(true);
    setPending(null);
    setDraft("");
    const h = active
      ? await api("/sessions/" + id + "/open", {})
      : await api("/sessions/" + id);
    if (selection.current !== id) return;
    localStorage.setItem("mini.sid", id);
    setRuns(h.runs);
    const prompt = choices.find((t) => t.id === session.template)?.prompt ?? "";
    setDraft(drafts.current.get(id) ?? (h.runs.length ? "" : prompt));
    setSid(id);
    setLink("已连接");
  }
  async function init(fresh = false) {
    try {
      setModel(await api("/model"));
      await api(fresh ? "/guest?fresh=true" : "/guest", {});
      if (fresh) {
        drafts.current.clear();
        retries.current.clear();
        selection.current = "";
        setSid("");
        setSessions([]);
        setDraft("");
        setPending(null);
        setRuns([]);
        setTraces({});
        setFocused("");
        track(true);
        localStorage.removeItem("mini.sid");
      }
      const [data, options] = await Promise.all([
        api("/sessions"),
        api("/templates"),
      ]);
      const list: Session[] = data.sessions;
      setSessions(list);
      setTemplates(options.templates);
      const active = list.find(
        (s) => s.sid === localStorage.getItem("mini.sid"),
      );
      if (list.length) await select(active ?? list[0], options.templates);
      else {
        choose();
        setLink("已连接");
      }
    } catch (e) {
      setLink("连接失败");
      notice(e);
    }
  }
  useEffect(() => {
    void init();
    const timer = window.setInterval(
      () => void api("/guest?renew=true", {}).catch(() => {}),
      3600000,
    );
    return () => window.clearInterval(timer);
  }, []);
  function track(enabled: boolean) {
    follow.current = enabled;
    setPaused(!enabled);
  }
  function jump(id: string) {
    setDrawer("");
    track(false);
    requestAnimationFrame(() => {
      const node = document.getElementById(id);
      if (node instanceof HTMLDetailsElement) node.open = true;
      node?.scrollIntoView({ block: "center" });
    });
  }
  function review(id: string) {
    setFocused(id);
    jump("turn-" + id);
  }
  function latest() {
    setFocused("");
    track(true);
    const element = log.current;
    if (element) element.scrollTop = element.scrollHeight;
  }
  useEffect(() => {
    const element = log.current;
    if (element && follow.current) element.scrollTop = element.scrollHeight;
  }, [runs, traces, pending?.aid]);
  useEffect(() => {
    if (!pending) return;
    setNow(performance.now());
    const timer = setInterval(() => setNow(performance.now()), 500);
    return () => clearInterval(timer);
  }, [pending?.aid]);

  useEffect(() => {
    if (!last || !sid) return;
    const rid = last.rid;
    let disposed = false;
    setPending(null);
    const close = subscribe<Batch>(
      rid,
      traces[rid] || [],
      (all, batch) => {
        if (selection.current !== sid) return;
        setTraces((old) => ({ ...old, [rid]: all }));
        setLiveUsage({ rid, usage: batch.usage });
        if (batch.pending) {
          const timestamp = performance.now();
          deadline.current =
            timestamp + (batch.pending.expires - batch.server_time) * 1000;
          setNow(timestamp);
        }
        setPending(batch.done ? null : batch.pending);
      },
      setLink,
      async () => {
        const [history, list] = await Promise.all([
          api("/sessions/" + sid),
          api("/sessions"),
        ]);
        if (!disposed && selection.current === sid) {
          setRuns(history.runs);
          setSessions(list.sessions);
        }
      },
    );
    return () => {
      disposed = true;
      close();
    };
  }, [sid, last?.rid]);

  useEffect(() => {
    if (!previous || !sid || terminal(traces[previous] || [])) return;
    return subscribe<Batch>(
      previous,
      traces[previous] || [],
      (all) => {
        if (selection.current === sid)
          setTraces((old) => ({ ...old, [previous]: all }));
      },
      (status) => {
        if (status === "凭证失效") setError("无法访问该轮次。");
      },
      async () => {},
    );
  }, [sid, previous]);

  async function send() {
    const content = draft.trim();
    if (!sid || busy || saving || !content) return;
    setError("");
    setSaving(true);
    const retry = retries.current.get(sid);
    const payload =
      retry?.content === content
        ? retry
        : { client_msg_id: crypto.randomUUID(), content };
    retries.current.set(sid, payload);
    try {
      const { run_id } = await api(`/sessions/${sid}/messages`, payload);
      drafts.current.delete(sid);
      retries.current.delete(sid);
      if (selection.current !== sid) return;
      setDraft("");
      setFocused("");
      track(true);
      setRuns((old) => [
        ...old.filter((r) => r.rid !== run_id),
        { rid: run_id, question: content, status: "running", answer: "" },
      ]);
      setSessions((old) =>
        old.map((s) =>
          s.sid === sid
            ? { ...s, title: s.title || content, status: "running" }
            : s,
        ),
      );
    } catch (e) {
      notice(e);
    } finally {
      setSaving(false);
    }
  }

  async function decide(choice: string) {
    if (
      !pending ||
      !last ||
      approvalBusy ||
      performance.now() >= deadline.current
    )
      return;
    setApprovalBusy(true);
    setError("");
    try {
      await api(`/runs/${last.rid}/approvals/${pending.aid}`, {
        decision: choice,
      });
      setPending((current) => (current?.aid === pending.aid ? null : current));
    } catch (e) {
      if (selection.current === sid) {
        if (
          e instanceof Error &&
          [errors.APPROVAL_EXPIRED, errors.APPROVAL_STALE].includes(e.message)
        )
          setPending((current) =>
            current?.aid === pending.aid ? null : current,
          );
        notice(e);
      }
    } finally {
      setApprovalBusy(false);
    }
  }
  const remaining = Math.max(0, Math.ceil((deadline.current - now) / 1000));
  return (
    <div className={"workspace " + drawer}>
      {drawer && (
        <button
          className="shade"
          aria-label="收起侧栏"
          onClick={() => setDrawer("")}
        />
      )}
      <aside className="rail">
        <div className="brand">
          <Mark />
          MiniClaude
        </div>
        <button className="new" disabled={saving} onClick={choose}>
          <Icon i="plus" />
          新建会话
        </button>
        <div className="caption">最近会话</div>
        <nav>
          {sessions.map((s) => (
            <button
              key={s.sid}
              disabled={saving}
              className={s.sid === sid ? "chosen" : ""}
              onClick={() => select(s, templates, true).catch(notice)}
            >
              <Icon i="chat" />
              <span>
                {s.title ||
                  templates.find((t) => t.id === s.template)?.name ||
                  "空白工作区"}
              </span>
              {s.sid === sid && pending ? (
                <small className="pending-label">待审批</small>
              ) : (
                s.status === "running" && <i aria-label="运行中" />
              )}
            </button>
          ))}
        </nav>
        <div className="visitor">
          <b>访</b>
          <div>
            匿名访客
            <small>
              {model?.mode === "live"
                ? "在线模型 · 工具审批"
                : "离线模拟 · 工具审批"}
            </small>
          </div>
          <button
            disabled={busy || saving}
            onClick={() => {
              if (confirm("切换后将无法找回本访客的会话。继续吗？"))
                void init(true);
            }}
          >
            切换
          </button>
        </div>
      </aside>
      <main>
        <header>
          <button
            className="menu"
            aria-label="会话列表"
            onClick={() => setDrawer("left")}
          >
            <Icon i="panels" />
          </button>
          <Icon i="folder" />
          {sid ? template?.name || "空白工作区" : "新建会话"}{" "}
          {sid ? (
            <SandboxStatus key={sid} sid={sid} busy={busy} />
          ) : (
            <span className="flag">独立工作区</span>
          )}
          <span className="connection">
            <i />
            {link}
          </span>
          <button className="info" onClick={() => setDrawer("right")}>
            <Icon i="pulse" />
            执行详情
          </button>
        </header>
        <div
          className="log"
          ref={log}
          onScroll={(e) => {
            const el = e.currentTarget;
            track(el.scrollHeight - el.clientHeight - el.scrollTop < 36);
          }}
        >
          <section>
            {!runs.length && (
              <div className="intro">
                <Mark />
                <h1>
                  {sid ? (template?.name ?? "空白工作区") : "从一个项目开始"}
                </h1>
                <p>
                  {sid
                    ? template
                      ? template.summary +
                        "。可在右侧浏览源码，也可以编辑下方问题后发送。"
                      : "可以从项目结构开始讨论，或试用受控依赖安装。发送后可逐条审批命令。"
                    : "每个会话都有独立工作区。发送问题后才会调用模型，文件写入与命令执行需经你批准。"}
                </p>
                {sid && current?.template === "blank" && (
                  <button
                    className="example"
                    onClick={() => {
                      edit(
                        "请分别执行 pip install six==1.17.0 和 npm install is-number@7.0.0，再用 Python 打印 six 的版本，用 Node.js 调用 is-number 判断 42 是否为数字。",
                      );
                      input.current?.focus();
                    }}
                  >
                    <Icon i="terminal" />
                    <div>
                      验证 Python 和 Node.js 依赖
                      <small>预填安装与验证命令 · six 和 is-number</small>
                    </div>
                    <Icon i="arrow" />
                  </button>
                )}
                {!sid &&
                  templates.map((t) => (
                    <button
                      key={t.id}
                      className="example"
                      disabled={saving}
                      onClick={() => void create(t.id)}
                    >
                      <Icon i="terminal" />
                      <div>
                        {t.id === "node"
                          ? "构建 Node.js 活动看板"
                          : t.id === "cart"
                            ? "修复 Python 购物车"
                            : "修复示例项目"}
                        <small>
                          {t.id === "node"
                            ? "npm"
                            : t.id === "cart"
                              ? "pytest"
                              : t.name}{" "}
                          · {t.summary}
                        </small>
                      </div>
                      <Icon i="arrow" />
                    </button>
                  ))}
                {!sid && (
                  <button
                    className="example"
                    disabled={saving || !model}
                    onClick={() => void create("blank")}
                  >
                    <Icon i="plus" />
                    <div>
                      从空白开始<small>新建空目录，讨论你的项目想法</small>
                    </div>
                    <Icon i="arrow" />
                  </button>
                )}
                <small className="privacy">
                  匿名访客 · 会话自最后活动起保留 24 小时 · 请勿提交敏感信息
                </small>
              </div>
            )}
            {runs.map((r, index) => (
              <article key={r.rid} id={"turn-" + r.rid}>
                <div className="question">{r.question}</div>
                <h4>
                  <Mark />
                  MiniClaude{" "}
                  <small>
                    {r.status === "committed"
                      ? "已保存"
                      : r.status === "running"
                        ? "执行中"
                        : r.status === "interrupted"
                          ? "已中断"
                          : "未完成"}
                  </small>
                  <button
                    className="review"
                    aria-pressed={selected?.rid === r.rid}
                    onClick={() => review(r.rid)}
                  >
                    第 {index + 1} 轮 · 查看执行
                  </button>
                </h4>
                {template?.id === "node" && (
                  <NodeChecks events={traces[r.rid] || []} />
                )}
                <ToolCards
                  events={traces[r.rid] || []}
                  busy={r.status === "running"}
                />
                {r.status === "running" ? (
                  <>
                    {pending ? (
                      <ApprovalCard
                        key={pending.aid}
                        item={pending}
                        decide={decide}
                        remaining={remaining}
                        disabled={approvalBusy}
                      />
                    ) : (
                      <p className="answer">
                        {text ||
                          (denied
                            ? "已拒绝操作，正在整理可用信息…"
                            : "正在分析项目…")}
                        <em />
                      </p>
                    )}
                  </>
                ) : (
                  <p className="answer">
                    {r.answer ||
                      (r.status === "interrupted"
                        ? recoveryLabels[r.recovery || "interrupted"]
                        : "本轮未完成，请检查模型配置或网络后重试。")}
                  </p>
                )}
                <UsageDetails
                  usage={
                    r.status === "running" && liveUsage?.rid === r.rid
                      ? liveUsage.usage
                      : r.usage
                  }
                  busy={r.status === "running"}
                />
              </article>
            ))}
          </section>
        </div>
        <footer>
          {paused && (
            <button className="latest" onClick={latest}>
              ↓ 回到最新{pending ? " · 有审批待处理" : ""}
            </button>
          )}
          {error && (
            <div className="error" role="alert">
              {error}
              <button onClick={() => setError("")}>
                <Icon i="close" />
              </button>
            </div>
          )}
          {last?.status === "committed" && (
            <button
              className="follow"
              onClick={() => {
                edit(followText);
                input.current?.focus();
              }}
            >
              {followText} <Icon i="arrow" />
            </button>
          )}
          {sid && (
            <div className="composer">
              <textarea
                aria-label="输入问题"
                ref={input}
                maxLength={2000}
                value={draft}
                rows={2}
                disabled={busy || saving || !sid}
                placeholder={
                  busy
                    ? "正在执行本轮任务…"
                    : "输入问题，Enter 发送，Shift + Enter 换行"
                }
                onChange={(e) => edit(e.target.value)}
                onKeyDown={(e) => {
                  if (
                    e.key === "Enter" &&
                    !e.shiftKey &&
                    !e.nativeEvent.isComposing &&
                    e.keyCode !== 229
                  ) {
                    e.preventDefault();
                    void send();
                  }
                }}
              />
              <div>
                <span>
                  <i />
                  {model?.model ?? "连接模型中"}
                </span>
                <small>
                  {model?.mode === "live"
                    ? "问题和工具结果将发送至模型服务"
                    : "固定演示流程 · 不调用外部 API"}
                </small>
                <button
                  aria-label="发送"
                  title="发送"
                  disabled={busy || saving || !draft.trim() || !sid}
                  onClick={send}
                >
                  <Icon i="up" />
                </button>
              </div>
            </div>
          )}
          {!sid && <small>{model?.model} · 选择工作区后可编辑问题</small>}
        </footer>
      </main>
      <aside className="activity">
        <div className="caption">执行详情</div>
        {selected && (
          <select
            aria-label="选择轮次"
            className="turn-select"
            value={selected.rid}
            onChange={(e) => review(e.target.value)}
          >
            {runs.map((run, index) => (
              <option key={run.rid} value={run.rid}>
                第 {index + 1} 轮 · {run.question.slice(0, 30)}
              </option>
            ))}
          </select>
        )}
        <Activity
          events={(selected && traces[selected.rid]) || []}
          busy={selected?.status === "running"}
          jump={jump}
        />
        {selected && (
          <UsageDetails
            usage={
              selected.status === "running" && liveUsage?.rid === selected.rid
                ? liveUsage.usage
                : selected.usage
            }
            busy={selected.status === "running"}
          />
        )}
        {sid && (
          <Files
            key={
              sid +
              events.filter(
                (e) =>
                  (e.type === "tool.call_finished" &&
                    e.data.tool_name === "write_file") ||
                  e.data.changed?.length,
              ).length
            }
            sid={sid}
          />
        )}
      </aside>
    </div>
  );
}

createRoot(document.getElementById("root")!).render(<App />);
