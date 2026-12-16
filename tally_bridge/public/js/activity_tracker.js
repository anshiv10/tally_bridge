// Tally Bridge: automatic working hours.
// Sends a quiet "still working" ping, but only if the user really used the
// mouse or keyboard since the last ping and the tab is visible.
(function () {
	if (window.__tb_tracker) return;
	window.__tb_tracker = true;
	let active = true; // page load counts as activity
	let minutes = 5;
	let timer = null;
	const mark = () => (active = true);
	["mousemove", "mousedown", "keydown", "scroll", "touchstart", "wheel"].forEach((e) =>
		window.addEventListener(e, mark, { passive: true })
	);
	function send() {
		if (!window.frappe || !frappe.session || frappe.session.user === "Guest") return;
		if (!active || document.hidden) return;
		active = false;
		fetch("/api/method/tally_bridge.work_hours.ping", {
			method: "POST",
			headers: { Accept: "application/json", "X-Frappe-CSRF-Token": frappe.csrf_token },
		})
			.then((r) => (r.ok ? r.json() : null))
			.then((d) => {
				const m = d && d.message && d.message.ping_minutes;
				if (d && d.message && !d.message.tracked) { clearInterval(timer); return; }
				if (m && m !== minutes) { minutes = m; start(); }
			})
			.catch(() => {});
	}
	function start() {
		clearInterval(timer);
		timer = setInterval(send, minutes * 60 * 1000);
	}
	document.addEventListener("visibilitychange", () => { if (!document.hidden) { active = true; send(); } });
	setTimeout(send, 3000);
	start();
})();
