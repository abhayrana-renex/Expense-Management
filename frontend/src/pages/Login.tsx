import { useRef, useState } from "react";
import type { KeyboardEvent } from "react";
import { useNavigate } from "react-router-dom";
import {
  AlertCircle, ArrowRight, Eye, EyeOff, KeyRound, Lock, User,
} from "lucide-react";
import { ApiError } from "../api/client";
import { useAuth } from "../auth/AuthContext";
import { BrandLogo, BrandMark, BrandWatermark } from "../components/Brand";

/** What went wrong, in one short line anyone understands. The server never says whether the
 *  username or the password was wrong (that would let anyone list valid usernames). */
function reason(err: unknown): string {
  if (!(err instanceof ApiError)) return "Unable to connect. Check your network and try again.";
  const info = (err.errors[0] ?? {}) as Record<string, unknown>;
  switch (err.code) {
    case "INVALID_CREDENTIALS":
      return "Invalid username or password.";
    case "ACCOUNT_LOCKED": {
      const until = info.locked_until ? new Date(String(info.locked_until)) : null;
      return until
        ? `Account locked. Try again after ${until.toLocaleTimeString("en-IN",
          { hour: "2-digit", minute: "2-digit" })}.`
        : "Account locked. Contact the administrator.";
    }
    case "ACCOUNT_INACTIVE":
      return "Account disabled. Contact the administrator.";
    case "RATE_LIMITED":
      return "Too many attempts. Try again in a minute.";
    default:
      return err.message || "Sign in failed. Please try again.";
  }
}
export function Login() {
  const { login } = useAuth();
  const navigate = useNavigate();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [show, setShow] = useState(false);
  const [caps, setCaps] = useState(false);
  const [editable, setEditable] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  /** Fields left empty on the last Sign in press (red border + the one message line). */
  const [missing, setMissing] = useState({ user: false, pass: false });
  const usernameRef = useRef<HTMLInputElement>(null);
  const passwordRef = useRef<HTMLInputElement>(null);

  const wrong = error instanceof ApiError && error.code === "INVALID_CREDENTIALS";

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    const gaps = { user: username.trim() === "", pass: password === "" };
    setMissing(gaps);
    if (gaps.user || gaps.pass) {
      setEditable(true);
      (gaps.user ? usernameRef : passwordRef).current?.focus({ preventScroll: true });
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const me = await login(username.trim(), password);
      navigate(me.must_change_password || me.password_expired ? "/change-password" : "/");
    } catch (err) {
      setError(err);
      if (err instanceof ApiError && err.code === "INVALID_CREDENTIALS") {
        setPassword(""); // retype it; the username stays
        setShow(false);
        passwordRef.current?.focus({ preventScroll: true });
      }
    } finally {
      setBusy(false);
    }
  }

  const capsCheck = (e: KeyboardEvent<HTMLInputElement>) =>
    setCaps(e.getModifierState?.("CapsLock") ?? false);
  // One line, in a space that is always there: nothing on the card moves when it changes.
  const message = missing.user && missing.pass ? "Please enter your username and password."
    : missing.user ? "Please enter your username."
      : missing.pass ? "Please enter your password."
        : error ? reason(error) : "";
  const capsNote = !message && caps ? "Caps Lock is on." : "";

  return (
    <div className="auth">
      <div className="auth-art">
        <BrandWatermark className="auth-watermark" />
        {/* Just the logo and the product name, centred. */}
        <div className="auth-art-inner">
          <BrandLogo className="auth-logo"
            after={<div className="auth-product">Expense Portal</div>}
            fallback={
              <div className="brand" style={{ padding: 0 }}>
                <div className="brand-mark" style={{ background: "#fff", color: "var(--brand-600)" }}>E</div>
                <div className="brand-name" style={{ color: "#fff" }}>Expense Portal</div>
              </div>} />
        </div>
      </div>

      <div className="auth-form">
        <div className="auth-mobile-brand">
          <BrandLogo className="auth-logo" fallback={null}
            after={<div className="auth-product">Expense Portal</div>} />
        </div>
        <form className="auth-card" onSubmit={submit} autoComplete="off" noValidate>
          <div className="auth-head">
            <BrandMark className="auth-icon"
              fallback={<div className="auth-icon"><KeyRound size={20} /></div>} />
            <h1>Sign in</h1>
          </div>

          {/* Shared office PCs: never pre-fill a saved login. Fields stay read-only until the
              person clicks into them, so the browser can't auto-insert stored credentials. */}
          <label className="auth-field">
            <span>Username</span>
            <div className={`auth-input ${wrong || missing.user ? "invalid" : ""}`}>
              <User size={16} />
              <input ref={usernameRef} name="ep-login-id" autoComplete="off" spellCheck={false}
                autoCapitalize="none" autoFocus readOnly={!editable} onFocus={() => setEditable(true)}
                value={username} aria-invalid={wrong || missing.user} onKeyUp={capsCheck}
                onChange={(e) => {
                  setUsername(e.target.value); setMissing((m) => ({ ...m, user: false }));
                  if (wrong) setError(null);
                }}
                placeholder="e.g. rkumar" />
            </div>
          </label>

          <label className="auth-field">
            <span>Password</span>
            <div className={`auth-input ${wrong || missing.pass ? "invalid" : ""}`}>
              <Lock size={16} />
              <input ref={passwordRef} type={show ? "text" : "password"} name="ep-login-secret"
                autoComplete="off" readOnly={!editable} onFocus={() => setEditable(true)}
                value={password} aria-invalid={wrong || missing.pass} onKeyUp={capsCheck}
                onKeyDown={capsCheck} onBlur={() => setCaps(false)}
                onChange={(e) => {
                  setPassword(e.target.value); setMissing((m) => ({ ...m, pass: false }));
                  if (wrong) setError(null);
                }}
                placeholder="Your password" />
              <button type="button" className="auth-eye" onClick={() => setShow((s) => !s)}
                aria-label={show ? "Hide password" : "Show password"} aria-pressed={show}>
                {show ? <EyeOff size={16} /> : <Eye size={16} />}
                <span>{show ? "Hide" : "Show"}</span>
              </button>
            </div>
          </label>

          <div className={`auth-msg ${capsNote ? "note" : ""}`} role="alert" aria-live="polite">
            {(message || capsNote) && <><AlertCircle size={14} />{message || capsNote}</>}
          </div>

          <button type="submit" className="btn btn-primary auth-submit" disabled={busy}
            aria-busy={busy}>
            {busy ? <><span className="spinner spinner-sm" />Signing in…</>
              : <>Sign in <ArrowRight size={16} /></>}
          </button>
        </form>
      </div>
    </div>
  );
}
