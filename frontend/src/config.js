// Frontend feature flags.
//
// AUTH_ENABLED: NEXUS V1 opens directly to the application (no login page).
// The frontend login page (pages/Auth.jsx) was removed upstream; the backend
// /api/v1/auth/* endpoints remain. The flag now only selects the Settings
// labels in the sidebar and command palette (see DEMO_AUTH_CHANGES.md).
export const AUTH_ENABLED = import.meta.env.VITE_AUTH_ENABLED === "true";

// Local identity shown in the UI when authentication is disabled.
export const DEMO_USER = { username: "Demo", email: "Local demo · no login" };
