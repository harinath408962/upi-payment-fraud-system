const signinForm = document.getElementById("signin-form");
const usernameInput = document.getElementById("signin-username");
const passwordInput = document.getElementById("signin-password");
const signinButton = document.getElementById("signin-button");
const signinButtonLabel = document.getElementById("signin-button-label");
const signinMessage = document.getElementById("signin-message");
const passwordToggle = document.getElementById("toggle-password");

function getSafeNextPath() {
  const requested = new URLSearchParams(window.location.search).get("next");
  if (
    requested &&
    requested.startsWith("/") &&
    !requested.startsWith("//") &&
    !requested.includes("\\")
  ) {
    return requested;
  }
  return "/dashboard";
}

function setMessage(message, state = "") {
  signinMessage.textContent = message;
  signinMessage.className = `signin-message${state ? ` is-${state}` : ""}`;
}

function setBusy(busy) {
  signinButton.disabled = busy;
  usernameInput.disabled = busy;
  passwordInput.disabled = busy;
  passwordToggle.disabled = busy;
  signinButtonLabel.textContent = busy ? "Signing in…" : "Sign in";
}

function responseError(payload, status) {
  if (status === 401) return "That username or password is incorrect. Try again.";
  if (status === 503) {
    return "Dashboard sign-in has not been configured by the operator.";
  }
  if (typeof payload?.detail === "string") return payload.detail;
  return `Sign-in could not be completed (HTTP ${status}).`;
}

passwordToggle.addEventListener("click", () => {
  const showing = passwordInput.type === "password";
  passwordInput.type = showing ? "text" : "password";
  passwordToggle.textContent = showing ? "Hide" : "Show";
  passwordToggle.setAttribute("aria-label", showing ? "Hide password" : "Show password");
  passwordToggle.setAttribute("aria-pressed", String(showing));
});

signinForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const username = usernameInput.value.trim();
  const password = passwordInput.value;

  if (!username) {
    setMessage("Enter your email or username.", "error");
    usernameInput.focus();
    return;
  }
  if (!password) {
    setMessage("Enter your password.", "error");
    passwordInput.focus();
    return;
  }

  setBusy(true);
  setMessage("Verifying your sign-in…", "loading");
  try {
    const response = await fetch("/auth/login", {
      method: "POST",
      credentials: "same-origin",
      headers: { Accept: "application/json", "Content-Type": "application/json" },
      body: JSON.stringify({ username, password }),
      cache: "no-store",
    });
    let payload = null;
    try {
      payload = await response.json();
    } catch {
      throw new Error("The sign-in service returned an invalid response.");
    }
    if (!response.ok || payload?.authenticated !== true) {
      throw new Error(responseError(payload, response.status));
    }
    passwordInput.value = "";
    setMessage("Sign-in successful. Opening your workspace…", "success");
    window.location.replace(getSafeNextPath());
  } catch (error) {
    setMessage(
      error instanceof Error ? error.message : "Unable to sign in right now.",
      "error",
    );
    setBusy(false);
    passwordInput.focus();
  }
});

async function checkExistingSession() {
  try {
    const response = await fetch("/auth/session", {
      credentials: "same-origin",
      headers: { Accept: "application/json" },
      cache: "no-store",
    });
    if (response.ok) {
      const session = await response.json();
      if (session?.authenticated === true) {
        window.location.replace(getSafeNextPath());
        return;
      }
    }
  } catch {
    setMessage("The sign-in service is unavailable. Check the server and try again.", "error");
    return;
  }
  setMessage("Enter your operator credentials to continue.");
  signinButton.disabled = false;
  usernameInput.focus();
}

checkExistingSession();
