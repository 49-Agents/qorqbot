const NT_STATUS_ORDER = ["todo", "white", "in_progress", "done"];   // left-click cycle
const NT_STATUS_LABEL = {todo: "Open", white: "White", in_progress: "In progress", done: "Done", blocked: "Blocked", cancelled: "Cancelled"};
const ntNextStatus = cur => NT_STATUS_ORDER[(NT_STATUS_ORDER.indexOf(cur) + 1) % NT_STATUS_ORDER.length];
const ntToggleBlockedStatus = cur => cur === "blocked" ? "todo" : "blocked";
const ntStatusClosed = status => ["done", "cancelled"].includes(status);
const ntIsTaskLine = raw => /^[ \t]*-/.test(raw || "");
const ntBallAttr = value => String(value).replace(/[&<>"]/g, c => c === "&" ? "&amp;" : c === "<" ? "&lt;" : c === ">" ? "&gt;" : "&quot;");
const ntBallLabel = status => `Status: ${NT_STATUS_LABEL[status] || status}. Click to change.`;
const ntBallHtml = (status, i) =>
  `<button type="button" class="ntball ntb-${ntBallAttr(status)}" data-i="${i}" aria-label="${ntBallAttr(ntBallLabel(status))}"><span class="ntdot"></span></button>`;
