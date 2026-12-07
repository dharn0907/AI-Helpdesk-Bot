import { useEffect, useRef, useState } from "react";

const API = "http://127.0.0.1:8000";

function storageKey(chatbot) {
  return `helpdesk-preview:${chatbot.public_id}`;
}

function createSessionId(chatbot) {
  const key = `${storageKey(chatbot)}:session`;
  let id = localStorage.getItem(key);
  if (!id) {
    id = `test-${chatbot.public_id}-${crypto.randomUUID()}`;
    localStorage.setItem(key, id);
  }
  return id;
}

export default function TestBot({ chatbot }) {
  const [sessionId] = useState(() => createSessionId(chatbot));
  const [messages, setMessages] = useState(() => {
    try {
      const saved = localStorage.getItem(storageKey(chatbot));
      return saved ? JSON.parse(saved) : [
        { role: "bot", text: `Hello! Welcome to ${chatbot.bot_name}. I'm here to help. What can I assist you with today?` }
      ];
    } catch {
      return [{ role: "bot", text: `Hello! Welcome to ${chatbot.bot_name}. I'm here to help. What can I assist you with today?` }];
    }
  });
  const [message, setMessage] = useState("");
  const [sending, setSending] = useState(false);
  const [requestError, setRequestError] = useState("");
  const messagesEndRef = useRef(null);

  useEffect(() => {
    localStorage.setItem(storageKey(chatbot), JSON.stringify(messages));
    messagesEndRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [messages, chatbot]);

  async function sendMessage(event) {
    event.preventDefault();
    const text = message.trim();
    if (!text || sending) return;

    setMessages(current => [...current, { role: "user", text }]);
    setMessage("");
    setRequestError("");
    setSending(true);

    try {
      const controller = new AbortController();
      const timeout = setTimeout(() => controller.abort(), 120000);
      let response;
      try {
        response = await fetch(`${API}/chat`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          signal: controller.signal,
          body: JSON.stringify({
            message: text,
            session_id: sessionId,
            bot_public_id: chatbot.public_id
          })
        });
      } finally {
        clearTimeout(timeout);
      }

      const data = await response.json();
      if (!response.ok) throw new Error(data.detail || "Chat request failed");
      setMessages(current => [...current, {
        role: "bot",
        text: data.reply || "The chatbot returned an empty response."
      }]);
    } catch (error) {
      const messageText = error.name === "AbortError"
        ? "The response took too long. Please try sending your message again."
        : error.message || "Unable to reach the chatbot.";
      setMessages(current => [...current, { role: "error", text: messageText }]);
      setRequestError(messageText);
    } finally {
      setSending(false);
    }
  }

  function clearConversation() {
    const confirmed = window.confirm("Clear this preview conversation and start a new test?");
    if (!confirmed) return;
    localStorage.removeItem(storageKey(chatbot));
    localStorage.removeItem(`${storageKey(chatbot)}:session`);
    window.location.reload();
  }

  return (
    <section className="bot-preview bot-preview-full">
      <div className="bot-preview-header">
        <div className="bot-preview-brand">
          <div className="bot-preview-avatar" aria-hidden="true">{(chatbot.bot_name || "B").slice(0, 1).toUpperCase()}</div>
          <div>
            <h2>{chatbot.bot_name}</h2>
            <p>CHATBOT PREVIEW</p>
          </div>
        </div>
        <div className="bot-preview-header-actions">
          <span className="bot-preview-status"><i /> Connected</span>
          <button type="button" className="bot-preview-clear" onClick={clearConversation}>New test</button>
        </div>
      </div>

      <div className="bot-preview-hint">
        Test your assistant here. Your preview transcript is saved in this browser.
      </div>

      <div className="bot-preview-messages" aria-live="polite">
        {messages.map((item, index) => (
          <div key={index} className={`bot-preview-message ${item.role}`}>
            {item.role !== "user" && (
              <div className="bot-preview-message-avatar" aria-hidden="true">
                {item.role === "error" ? "!" : (chatbot.bot_name || "B").slice(0, 1).toUpperCase()}
              </div>
            )}
            <div className="bot-preview-bubble">{item.text}</div>
          </div>
        ))}
        {sending && <div className="bot-preview-thinking">Assistant is responding…</div>}
        <div ref={messagesEndRef} />
      </div>

      {requestError && <p className="bot-preview-error" role="alert">{requestError}</p>}

      <form className="bot-preview-form" onSubmit={sendMessage}>
        <input
          value={message}
          onChange={event => setMessage(event.target.value)}
          placeholder="Type your message here…"
          aria-label="Message"
          disabled={sending}
        />
        <button type="submit" disabled={sending || !message.trim()}>
          {sending ? "Responding…" : "Send"}
        </button>
      </form>
      <div className="bot-preview-footer">Conversation is sent to your configured chatbot API.</div>
    </section>
  );
}
