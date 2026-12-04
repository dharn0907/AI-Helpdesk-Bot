import { useEffect, useState } from "react";
import AdminDashboard from "./AdminDashboard";
import TestBot from "./TestBot";
import "./index.css";

const API = "http://127.0.0.1:8000";

const navigation = [
  ["workspace-overview", "Overview", "01"],
  ["workspace-conversations", "Conversations", "02"],
  ["workspace-tickets", "Support tickets", "03"],
  ["workspace-agents", "Support agents", "04"],
  ["workspace-support-email", "Support email", "05"],
  ["workspace-ticket-intake", "Ticket information", "06"],
  ["workspace-inactivity", "Inactivity rules", "07"],
  ["workspace-email-delivery", "Email delivery", "08"],
  ["workspace-bot-config", "Bot instructions", "09"],
  ["workspace-knowledge-base", "Knowledge base", "10"],
];

export default function BotManager({ session }) {
  const [bots, setBots] = useState([]);
  const [selectedBot, setSelectedBot] = useState(null);
  const [botName, setBotName] = useState("");
  const [description, setDescription] = useState("");
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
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
      const activeBots = Array.isArray(data)
        ? data.filter(bot => String(bot.status || "").toLowerCase() !== "inactive")
        : [];
      setBots(activeBots);
      setSelectedBot(current => current
        ? activeBots.find(bot => String(bot.id) === String(current.id)) || activeBots[0] || null
        : activeBots[0] || null);
    } catch (e) {
      setError(e.message);
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    loadBots();
  }, [session.token, session.company.id]);

  async function createBot(e) {
    e.preventDefault();
    if (!botName.trim()) return;
    setSaving(true);
    setError("");
    try {
      const res = await fetch(`${API}/companies/current/chatbots`, {
        method: "POST",
        headers,
        body: JSON.stringify({
          bot_name: botName.trim(),
          description: description.trim(),
        }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "Bot creation failed");
      setBotName("");
      setDescription("");
      await loadBots();
      setSelectedBot(data);
    } catch (e) {
      setError(e.message);
    } finally {
      setSaving(false);
    }
  }

  const scrollToSection = (id) => {
    document.getElementById(id)?.scrollIntoView({ behavior: "smooth", block: "start" });
  };

  if (selectedBot) {
    return (
      <div className="admin-workspace">
        <header className="workspace-topbar">
          <div className="workspace-brand">
            <span className="workspace-brand-mark">✦</span>
            <div><strong>Helpdesk</strong><small>WORKSPACE</small></div>
          </div>
          <div className="workspace-topbar-center">
            <span className="workspace-company">{session.company.name}</span>
            <span className="workspace-separator">/</span>
            <strong>{selectedBot.bot_name}</strong>
            <span className="workspace-live"><i /> Active workspace</span>
          </div>
          <div className="workspace-topbar-actions">
            <button type="button" className="workspace-switch" onClick={() => setSelectedBot(null)}>All chatbots</button>
          </div>
        </header>

        <aside className="workspace-sidebar">
          <div className="workspace-sidebar-label">WORKSPACE</div>
          <div className="workspace-current-bot">
            <span className="workspace-bot-icon">✦</span>
            <div><strong>{selectedBot.bot_name}</strong><small>Configuration</small></div>
          </div>
          <div className="workspace-sidebar-label workspace-sections-label">CONFIGURATION</div>
          <nav aria-label="Workspace sections">
            {navigation.map(([id, label, number]) => (
              <button key={id} type="button" className="workspace-nav-item" onClick={() => scrollToSection(id)}>
                <span className="workspace-nav-number">{number}</span>
                <span>{label}</span>
              </button>
            ))}
          </nav>
          <div className="workspace-sidebar-foot">
            <span className="workspace-secure-dot" />
            <span>Company data is isolated</span>
          </div>
        </aside>

        <div className="workspace-main">
          <AdminDashboard
            session={session}
            chatbot={selectedBot}
            onBack={() => setSelectedBot(null)}
          />
        </div>

        <aside className="workspace-preview">
          <div className="workspace-preview-heading">
            <div><span>LIVE PREVIEW</span><strong>Try your assistant</strong></div>
            <span className="workspace-preview-status"><i /> Ready</span>
          </div>
          <p className="workspace-preview-copy">Test responses while you configure your chatbot. Messages use the live chat API.</p>
          <TestBot key={selectedBot.public_id} chatbot={selectedBot} />
        </aside>
      </div>
    );
  }

  return (
    <div className="bot-library-page">
      <div className="bot-library-header">
        <div><span className="workspace-eyebrow">COMPANY WORKSPACE</span><h1>Your chatbots</h1><p>Manage the assistants deployed for {session.company.name}.</p></div>
        <span className="workspace-company-chip">{session.company.name}</span>
      </div>
      <div className="bot-library-layout">
        <div className="bot-library-content">
          <form onSubmit={createBot} className="bot-create-form">
            <div><strong>Create a chatbot</strong><p>Start with a new assistant for your company.</p></div>
            <div className="bot-create-fields">
              <input value={botName} onChange={e => setBotName(e.target.value)} placeholder="Chatbot name" required />
              <input value={description} onChange={e => setDescription(e.target.value)} placeholder="Description (optional)" />
              <button type="submit" disabled={saving}>{saving ? "Creating..." : "Create chatbot"}</button>
            </div>
          </form>
          {error && <div className="workspace-error">{error}</div>}
          {loading ? <div className="workspace-loading">Loading your chatbots…</div> : (
            <div className="bot-library-grid">
              {bots.map(bot => (
                <button key={bot.id} className="bot-library-card" onClick={() => setSelectedBot(bot)}>
                  <span className="bot-library-card-icon">✦</span>
                  <strong>{bot.bot_name}</strong>
                  <p>{bot.description || "Your company AI assistant"}</p>
                  <span className="bot-library-card-footer"><i /> {bot.status || "Active"} <b>Open workspace →</b></span>
                </button>
              ))}
              {bots.length === 0 && !loading && <div className="bot-library-empty"><strong>No chatbots yet</strong><p>Create your first chatbot to open its configuration and live preview.</p></div>}
            </div>
          )}
        </div>
        <div className="bot-library-aside">
          <div className="bot-library-aside-orb">✦</div>
          <span>YOUR AI WORKSPACE</span>
          <h2>One place to build, configure and test.</h2>
          <p>Set up your assistant, connect your knowledge and preview its responses before deployment.</p>
        </div>
      </div>
    </div>
  );
}
