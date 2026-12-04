import { useEffect, useState } from "react";
import {
  Routes, Route, Navigate, NavLink, useNavigate, useParams
} from "react-router-dom";
import {
  LayoutDashboard, MessagesSquare, Ticket, Users, Mail, ClipboardList,
  Clock3, Send, SlidersHorizontal, BookOpen, Bot, ArrowLeft, Sparkles
} from "lucide-react";
import AdminDashboard from "./AdminDashboard";
import TestBot from "./TestBot";
import "./index.css";

const API = "http://127.0.0.1:8000";

const navigation = [
  { path: "overview", label: "Overview", icon: LayoutDashboard },
  { path: "conversations", label: "Conversations", icon: MessagesSquare },
  { path: "tickets", label: "Support tickets", icon: Ticket },
  { path: "agents", label: "Support agents", icon: Users },
  { path: "support-email", label: "Support email", icon: Mail },
  { path: "ticket-information", label: "Ticket information", icon: ClipboardList },
  { path: "inactivity", label: "Inactivity rules", icon: Clock3 },
  { path: "email-delivery", label: "Email delivery", icon: Send },
  { path: "bot-configuration", label: "Bot configuration", icon: SlidersHorizontal },
  { path: "knowledge-base", label: "Knowledge base", icon: BookOpen },
];

function WorkspaceLayout({ session, chatbot }) {
  const { section = "overview" } = useParams();
  const navigate = useNavigate();
  const current = navigation.find(item => item.path === section) || navigation[0];

  if (!chatbot) return <div className="workspace-loading">Loading chatbot workspace…</div>;

  return (
    <div className="admin-workspace admin-workspace-routed">
      <header className="workspace-topbar">
        <button type="button" className="workspace-brand workspace-brand-button" onClick={() => navigate("/")}>
          <span className="workspace-brand-mark"><Sparkles size={19} /></span>
          <span><strong>Helpdesk</strong><small>COMPANY WORKSPACE</small></span>
        </button>
        <div className="workspace-topbar-center">
          <span className="workspace-company">{session.company.name}</span>
          <span className="workspace-separator">/</span>
          <strong>{chatbot.bot_name}</strong>
        </div>
        <div className="workspace-topbar-actions">
          <button type="button" className="workspace-preview-launch" onClick={() => navigate(`/workspace/${chatbot.id}/preview`)}>
            <Bot size={16} /> Open chatbot preview
          </button>
          <button type="button" className="workspace-switch" onClick={() => navigate("/")}>All chatbots</button>
        </div>
      </header>

      <aside className="workspace-sidebar">
        <div className="workspace-sidebar-label">CHATBOT WORKSPACE</div>
        <div className="workspace-current-bot">
          <span className="workspace-bot-icon"><Bot size={19} /></span>
          <div><strong>{chatbot.bot_name}</strong><small>Configuration & insights</small></div>
        </div>
        <div className="workspace-sidebar-label workspace-sections-label">MANAGE</div>
        <nav aria-label="Chatbot workspace pages">
          {navigation.map(({ path, label, icon: Icon }) => (
            <NavLink
              key={path}
              to={`/workspace/${chatbot.id}/${path}`}
              end
              className={({ isActive }) => `workspace-nav-item ${isActive ? "active" : ""}`}
            >
              <Icon size={17} strokeWidth={1.8} />
              <span>{label}</span>
            </NavLink>
          ))}
        </nav>
        <div className="workspace-sidebar-foot">
          <span className="workspace-secure-dot" />
          <span>Company data is isolated</span>
        </div>
      </aside>

      <main className="workspace-main workspace-main-routed">
        <div className="workspace-page-heading">
          <div><span>CHATBOT SETTINGS</span><h1>{current.label}</h1><p>Manage {current.label.toLowerCase()} for {chatbot.bot_name}.</p></div>
          <span className="workspace-page-company">{session.company.name}</span>
        </div>
        <AdminDashboard
          session={session}
          chatbot={chatbot}
          activeSection={section}
          onBack={() => navigate("/")}
        />
      </main>
    </div>
  );
}

function FullScreenPreview({ chatbot, session }) {
  const navigate = useNavigate();
  if (!chatbot) return <div className="workspace-loading">Loading chatbot preview…</div>;

  return (
    <div className="full-screen-preview">
      <header className="full-preview-topbar">
        <button type="button" className="full-preview-back" onClick={() => navigate(`/workspace/${chatbot.id}/overview`)}>
          <ArrowLeft size={18} /> Back to workspace
        </button>
        <div className="full-preview-title">
          <span className="full-preview-bot-icon"><Sparkles size={19} /></span>
          <div><strong>{chatbot.bot_name}</strong><small>LIVE CHATBOT PREVIEW</small></div>
        </div>
        <span className="full-preview-company">{session.company.name}</span>
      </header>
      <div className="full-preview-body">
        <div className="full-preview-intro">
          <span className="workspace-eyebrow">REAL-TIME TEST ENVIRONMENT</span>
          <h1>Chat with your assistant</h1>
          <p>Try questions and support scenarios to see how your configured chatbot responds.</p>
        </div>
        <TestBot key={chatbot.public_id} chatbot={chatbot} />
      </div>
    </div>
  );
}

function BotLibrary({ bots, loading, error, session, onCreate }) {
  const navigate = useNavigate();
  const [botName, setBotName] = useState("");
  const [description, setDescription] = useState("");
  const [saving, setSaving] = useState(false);

  async function submit(e) {
    e.preventDefault();
    if (!botName.trim()) return;
    setSaving(true);
    try {
      const bot = await onCreate(botName.trim(), description.trim());
      setBotName("");
      setDescription("");
      if (bot) navigate(`/workspace/${bot.id}/overview`);
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="bot-library-page">
      <div className="bot-library-header">
        <div><span className="workspace-eyebrow">COMPANY WORKSPACE</span><h1>Your chatbots</h1><p>Choose an assistant to manage its settings, knowledge and conversations.</p></div>
        <span className="workspace-company-chip">{session.company.name}</span>
      </div>
      <div className="bot-library-layout">
        <div className="bot-library-content">
          <form onSubmit={submit} className="bot-create-form">
            <div><strong>Create a chatbot</strong><p>Start with a new assistant for your company.</p></div>
            <div className="bot-create-fields">
              <input value={botName} onChange={e => setBotName(e.target.value)} placeholder="Chatbot name" required />
              <input value={description} onChange={e => setDescription(e.target.value)} placeholder="Description (optional)" />
              <button type="submit" disabled={saving}>{saving ? "Creating…" : "Create chatbot"}</button>
            </div>
          </form>
          {error && <div className="workspace-error">{error}</div>}
          {loading ? <div className="workspace-loading">Loading your chatbots…</div> : (
            <div className="bot-library-grid">
              {bots.map(bot => (
                <button key={bot.id} className="bot-library-card" onClick={() => navigate(`/workspace/${bot.id}/overview`)}>
                  <span className="bot-library-card-icon"><Bot size={20} /></span>
                  <strong>{bot.bot_name}</strong>
                  <p>{bot.description || "Your company AI assistant"}</p>
                  <span className="bot-library-card-footer"><i /> {bot.status || "Active"} <b>Open workspace →</b></span>
                </button>
              ))}
              {bots.length === 0 && <div className="bot-library-empty"><strong>No active chatbots yet</strong><p>Create your first chatbot to open its configuration and full-screen preview.</p></div>}
            </div>
          )}
        </div>
        <div className="bot-library-aside">
          <div className="bot-library-aside-orb"><Sparkles size={28} /></div>
          <span>YOUR AI WORKSPACE</span>
          <h2>Build, configure and test in one place.</h2>
          <p>Manage your assistant, connect company knowledge and test real responses in a dedicated full-screen preview.</p>
        </div>
      </div>
    </div>
  );
}

export default function BotManager({ session }) {
  const [bots, setBots] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  const headers = {
    Authorization: `Bearer ${session.token}`,
    "X-Company-ID": String(session.company.id),
    "Content-Type": "application/json",
  };

  async function loadBots() {
    setLoading(true);
    setError("");
    try {
      const res = await fetch(`${API}/companies/current/chatbots`, { headers });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "Could not load chatbots");
      setBots(Array.isArray(data)
        ? data.filter(bot => String(bot.status || "").toLowerCase() !== "inactive")
        : []);
    } catch (e) {
      setError(e.message);
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => { loadBots(); }, [session.token, session.company.id]);

  async function createBot(name, description) {
    setError("");
    try {
      const res = await fetch(`${API}/companies/current/chatbots`, {
        method: "POST", headers,
        body: JSON.stringify({ bot_name: name, description }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "Bot creation failed");
      await loadBots();
      const created = data.bot || data.chatbot || data;
      setBots(current => current.some(bot => String(bot.id) === String(created.id))
        ? current
        : [...current, created]);
      return created;
    } catch (e) {
      setError(e.message);
      return null;
    }
  }

  return (
    <Routes>
      <Route path="/" element={<BotLibrary bots={bots} loading={loading} error={error} session={session} onCreate={createBot} />} />
      <Route path="/workspace/:botId/preview" element={<PreviewRoute bots={bots} loading={loading} session={session} />} />
      <Route path="/workspace/:botId/:section" element={<WorkspaceRoute bots={bots} loading={loading} session={session} />} />
      <Route path="*" element={<Navigate to="/" replace />} />
    </Routes>
  );
}

function WorkspaceRoute({ bots, loading, session }) {
  const { botId, section } = useParams();
  const validSection = navigation.some(item => item.path === section);
  const chatbot = bots.find(bot => String(bot.id) === String(botId));
  if (loading) return <div className="workspace-loading">Loading chatbot workspace…</div>;
  if (!chatbot) return <Navigate to="/" replace />;
  if (!validSection) return <Navigate to={`/workspace/${botId}/overview`} replace />;
  return <WorkspaceLayout session={session} chatbot={chatbot} />;
}

function PreviewRoute({ bots, loading, session }) {
  const { botId } = useParams();
  const chatbot = bots.find(bot => String(bot.id) === String(botId));
  if (loading) return <div className="workspace-loading">Loading chatbot preview…</div>;
  if (!chatbot) return <Navigate to="/" replace />;
  return <FullScreenPreview session={session} chatbot={chatbot} />;
}
