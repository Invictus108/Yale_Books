import { useEffect, useState } from 'react';
import type { FormEvent } from 'react';
import axios from 'axios';
import { API_URL } from '../config';
import './Login.css'

type LoginProps = {
  onLogin?: (netid: string) => void;
};

type Mode = "signin" | "register";

export default function Login({ onLogin }: LoginProps){
    const [demo, setDemo] = useState(false);
    const [mode, setMode] = useState<Mode>("signin");
    const [username, setUsername] = useState("");
    const [password, setPassword] = useState("");
    const [confirm, setConfirm] = useState("");
    const [demoNetid, setDemoNetid] = useState("");
    const [error, setError] = useState("");
    const [submitting, setSubmitting] = useState(false);

    // surface a failed CAS round trip (backend redirects to /?login_error=...)
    useEffect(() => {
        const reason = new URLSearchParams(window.location.search).get("login_error");
        if (reason === "cas_unavailable") {
            setError("Yale CAS could not be reached. Sign in with a username and password instead.");
        } else if (reason === "missing_ticket") {
            setError("CAS did not return a login ticket. Please try again.");
        }
    }, []);

    // ask the backend whether the passwordless demo login is enabled
    useEffect(() => {
        axios.get("/api/auth_mode")
            .then((res) => setDemo(Boolean(res.data.demo)))
            .catch(() => setDemo(false));
    }, []);

    const goToCas = () => (window.location.href = `${API_URL}/login`);

    const finish = (netid: string) => {
        if (onLogin) {
            onLogin(netid);
        } else {
            window.location.reload();
        }
    };

    const submit = async (url: string, body: object) => {
        setSubmitting(true);
        setError("");
        try {
            const res = await axios.post(url, body);
            finish(res.data.netid);
        } catch (err: any) {
            setError(err?.response?.data?.error || "Could not log in. Please try again.");
            setSubmitting(false);
        }
    };

    const handlePasswordSubmit = (e: FormEvent) => {
        e.preventDefault();
        const cleaned = username.trim().toLowerCase();
        if (!cleaned || !password) {
            setError("Please enter a username and password.");
            return;
        }
        if (mode === "register") {
            if (password.length < 8) {
                setError("Password must be at least 8 characters.");
                return;
            }
            if (password !== confirm) {
                setError("Passwords do not match.");
                return;
            }
        }
        const url = mode === "register" ? "/api/register" : "/api/password_login";
        submit(url, { username: cleaned, password });
    };

    const handleDemoSubmit = (e: FormEvent) => {
        e.preventDefault();
        const cleaned = demoNetid.trim().toLowerCase();
        if (!cleaned) {
            setError("Please enter your NetID.");
            return;
        }
        submit("/demo_login", { netid: cleaned });
    };

    const switchMode = () => {
        setMode(mode === "signin" ? "register" : "signin");
        setError("");
        setConfirm("");
    };

    return (
  <div id="not-logged-page" className="not-logged-page">
  <div className="not-logged-card">
    <h1 className="not-logged-title">
      {mode === "signin" ? "Sign in to Yale Books" : "Create an account"}
    </h1>
    <p className="not-logged-text">
      {mode === "signin"
        ? "Sign in with your username and password."
        : "Pick a username and a password (at least 8 characters)."}
    </p>

    <form className="demo-login-form" onSubmit={handlePasswordSubmit}>
      <label className="demo-login-label" htmlFor="login-username">Username</label>
      <input
        id="login-username"
        className="demo-login-input"
        type="text"
        value={username}
        onChange={(e) => setUsername(e.target.value)}
        autoComplete="username"
        autoFocus
      />

      <label className="demo-login-label" htmlFor="login-password">Password</label>
      <input
        id="login-password"
        className="demo-login-input"
        type="password"
        value={password}
        onChange={(e) => setPassword(e.target.value)}
        autoComplete={mode === "signin" ? "current-password" : "new-password"}
      />

      {mode === "register" && (
        <>
          <label className="demo-login-label" htmlFor="login-confirm">Confirm password</label>
          <input
            id="login-confirm"
            className="demo-login-input"
            type="password"
            value={confirm}
            onChange={(e) => setConfirm(e.target.value)}
            autoComplete="new-password"
          />
        </>
      )}

      {error && <p className="demo-login-error">{error}</p>}

      <button
        className="primary-button not-logged-button"
        type="submit"
        disabled={submitting}
      >
        {submitting
          ? "Please wait..."
          : mode === "signin" ? "Sign in" : "Create account"}
      </button>
    </form>

    <p className="demo-login-note">
      {mode === "signin" ? "New here? " : "Already have an account? "}
      <button type="button" className="login-mode-switch" onClick={switchMode}>
        {mode === "signin" ? "Create an account" : "Sign in"}
      </button>
    </p>

    {demo && (
      <details className="cas-dropdown">
        <summary className="cas-dropdown-summary">Demo login (NetID only, no password)</summary>
        <div className="cas-dropdown-body">
          <form className="demo-login-form" onSubmit={handleDemoSubmit}>
            <label className="demo-login-label" htmlFor="demo-netid">NetID</label>
            <input
              id="demo-netid"
              className="demo-login-input"
              type="text"
              value={demoNetid}
              onChange={(e) => setDemoNetid(e.target.value)}
              placeholder="abc123"
            />
            <button
              className="primary-button not-logged-button"
              type="submit"
              disabled={submitting}
            >
              Continue
            </button>
          </form>
        </div>
      </details>
    )}

    <details className="cas-dropdown">
      <summary className="cas-dropdown-summary">Log in with Yale CAS instead</summary>
      <div className="cas-dropdown-body">
        <button
          className="primary-button not-logged-button"
          type="button"
          onClick={goToCas}
        >
          Login with CAS
        </button>
      </div>
    </details>
  </div>
</div>
    )
}
