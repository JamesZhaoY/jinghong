// Entry point: load shared core first, then feature modules in their original
// top-level order. init.js must stay last — it performs all DOM event wiring.
import "./js/core.js";
import "./js/shell.js";
import "./js/settings.js";
import "./js/chat.js";
import "./js/sessions.js";
import "./js/workspace.js";
import "./js/init.js";
