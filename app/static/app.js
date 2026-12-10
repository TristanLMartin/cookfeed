const $ = (id) => document.getElementById(id);
const state = { page: 1, hasMore: true, loading: false, photo: null, recipe: null, mealieUrl: "", groupSlug: "home" };

/* ---------------- auth ---------------- */

async function boot() {
  try {
    const me = await fetch("/api/me").then((r) => (r.ok ? r.json() : Promise.reject()));
    state.mealieUrl = me.mealieUrl || "";
    state.groupSlug = me.groupSlug || state.groupSlug;
    show();
  } catch {
    $("login").hidden = false;
  }
}

$("login-form").onsubmit = async (e) => {
  e.preventDefault();
  const err = $("login-error");
  err.hidden = true;
  const body = new FormData();
  body.append("username", $("email").value.trim());
  body.append("password", $("password").value);
  const r = await fetch("/api/login", { method: "POST", body });
  if (!r.ok) {
    err.textContent =
      r.status === 429 ? "Too many attempts. Wait a few minutes and try again."
      : r.status === 502 ? "Can't reach Mealie right now. Try again shortly."
      : "Wrong email or password.";
    err.hidden = false;
    return;
  }
  $("login").hidden = true;
  boot();
};

$("logout").onclick = async () => {
  await fetch("/api/logout", { method: "POST" });
  location.reload();
};

function show() {
  $("login").hidden = true;
  $("app").hidden = false;
  loadMore();
}

/* ---------------- feed ---------------- */

function when(ts) {
  const d = new Date(ts.endsWith("Z") || ts.includes("+") ? ts : ts + "Z");
  const mins = Math.round((Date.now() - d) / 60000);
  if (mins < 1) return "just now";
  if (mins < 60) return `${mins}m ago`;
  if (mins < 1440) return `${Math.round(mins / 60)}h ago`;
  if (mins < 10080) return `${Math.round(mins / 1440)}d ago`;
  return d.toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

function card(p) {
  const el = document.createElement("article");
  el.className = "post";

  const initial = ((p.author || "").match(/[\p{L}\p{N}]/u) || ["?"])[0].toUpperCase();
  const avatar = p.avatar
    ? `<img class="avatar" src="${esc(p.avatar)}" alt="">`
    : `<span class="dot">${esc(initial)}</span>`;

  const shot = p.photo ? `<img class="shot" src="${esc(p.photo)}" alt="" loading="lazy">` : "";

  const link =
    p.recipeSlug && state.mealieUrl
      ? `<a class="recipe" href="${esc(`${state.mealieUrl}/g/${encodeURIComponent(state.groupSlug)}/r/${encodeURIComponent(p.recipeSlug)}`)}" target="_blank" rel="noopener">${esc(p.recipeName || "recipe")}</a>`
      : p.recipeName
        ? `<span class="recipe">${esc(p.recipeName)}</span>`
        : "";

  el.innerHTML = `
    ${shot}
    <div class="body">
      <div class="who">${avatar}<b>${esc(p.author)}</b><time>${when(p.timestamp)}</time></div>
      ${link}
      ${p.message ? `<p class="msg">${esc(p.message)}</p>` : ""}
    </div>`;

  // Fall back to the author's initial if the avatar fails to load. Attached
  // here rather than as an inline onerror attribute.
  const img = el.querySelector("img.avatar");
  if (img) {
    img.addEventListener(
      "error",
      () => img.replaceWith(Object.assign(document.createElement("span"), { className: "dot", textContent: initial })),
      { once: true },
    );
  }
  return el;
}

const esc = (s) =>
  String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

async function loadMore() {
  if (state.loading || !state.hasMore) return;
  state.loading = true;
  try {
    const d = await fetch(`/api/feed?page=${state.page}`).then((r) => r.json());
    state.mealieUrl = d.mealieUrl || state.mealieUrl;
    d.items.forEach((p) => $("feed").appendChild(card(p)));
    state.hasMore = d.hasMore;
    state.page += 1;
    if (!$("feed").children.length) {
      $("feed").innerHTML = `<div class="empty">Nothing cooked yet.<br>Tap the camera to be first.</div>`;
    }
  } finally {
    state.loading = false;
  }
}

new IntersectionObserver((es) => es[0].isIntersecting && loadMore(), { rootMargin: "600px" })
  .observe($("sentinel"));

/* ---------------- compose ----------------
   Tap 1 opens the camera, tap 2 is the shutter, tap 3 picks the recipe,
   tap 4 posts. The note is optional and there is deliberately no cropper. */

$("camera").onchange = async (e) => {
  const file = e.target.files[0];
  if (!file) return;
  state.photo = file;
  state.recipe = null;
  $("preview").src = URL.createObjectURL(file);
  $("note").value = "";
  $("search").value = "";
  $("compose-error").hidden = true;
  $("compose").hidden = false;
  loadPicks("");
};

$("cancel").onclick = () => {
  $("compose").hidden = true;
  $("camera").value = "";
  if ($("preview").src.startsWith("blob:")) URL.revokeObjectURL($("preview").src);
};

let searchTimer;
$("search").oninput = (e) => {
  clearTimeout(searchTimer);
  const q = e.target.value.trim();
  searchTimer = setTimeout(() => loadPicks(q), 220);
};

async function loadPicks(q) {
  const d = await fetch(`/api/recipes?q=${encodeURIComponent(q)}`).then((r) => r.json());
  const box = $("picks");
  box.innerHTML = "";
  d.items.forEach((r) => {
    const b = document.createElement("button");
    b.className = "pick";
    b.type = "button";
    b.textContent = r.name;
    b.setAttribute("aria-pressed", String(state.recipe?.id === r.id));
    b.onclick = () => {
      state.recipe = r;
      [...box.children].forEach((c) => c.setAttribute("aria-pressed", "false"));
      b.setAttribute("aria-pressed", "true");
    };
    box.appendChild(b);
  });
  if (!d.items.length) box.innerHTML = `<span class="muted">No recipes match.</span>`;
}

$("post").onclick = async () => {
  const err = $("compose-error");
  err.hidden = true;
  if (!state.recipe) {
    err.textContent = "Pick a recipe first.";
    err.hidden = false;
    return;
  }
  $("post").disabled = true;
  $("post").textContent = "Posting…";
  try {
    const body = new FormData();
    body.append("recipe_id", state.recipe.id);
    body.append("recipe_slug", state.recipe.slug || "");
    body.append("message", $("note").value.trim());
    if (state.photo) body.append("photo", state.photo, state.photo.name || "photo.jpg");

    const r = await fetch("/api/cook", { method: "POST", body });
    if (r.status === 413) throw new Error("too large");
    if (!r.ok) throw new Error(await r.text());

    $("compose").hidden = true;
    $("camera").value = "";
    // Reload from the top so the new post is visible immediately.
    $("feed").innerHTML = "";
    state.page = 1;
    state.hasMore = true;
    await loadMore();
    window.scrollTo({ top: 0, behavior: "smooth" });
  } catch (e) {
    err.textContent = e.message === "too large" ? "That photo is too large." : "Could not post. Try again.";
    err.hidden = false;
  } finally {
    $("post").disabled = false;
    $("post").textContent = "Post";
  }
};

if ("serviceWorker" in navigator) navigator.serviceWorker.register("/static/sw.js").catch(() => {});

boot();
