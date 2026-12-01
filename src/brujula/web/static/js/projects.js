"use strict";

const projectView = (() => {
  let selected = null;
  let busy = false;
  let subscriptions = [];
  let editing = null;
  let paying = null;
  let focusSubscription = null;
  const root = "/api/proyectos";
  const element = (id) => document.getElementById(id);
  const options = (items, placeholder) =>
    `<option value="">${placeholder}</option>` + items.map(([key, label]) =>
      `<option value="${esc(key)}">${esc(label)}</option>`).join("");

  function error(message = "") {
    const modalErrors = {
      "project-create-dialog": "project-create-error",
      "project-subscription-editor": "project-subscription-editor-error",
      "project-subscription-dialog": "project-subscription-error",
    };
    const activeDialog = Object.keys(modalErrors).find((id) => element(id).open);
    const activeError = modalErrors[activeDialog] || "project-error";
    for (const id of ["project-error", ...Object.values(modalErrors)]) {
      const output = element(id);
      output.hidden = !message || id !== activeError;
      output.textContent = output.hidden ? "" : message;
    }
  }

  function setupSubscriptionOptions() {
    const subscription = element("project-subscription-form");
    const accounts = state.catalogos.cuentas.map((account) => [account.id, account.nombre]);
    subscription.elements.account_id.innerHTML = options(accounts, "Selecciona una cuenta");

  }

  function openSubscriptionEditor(sub = null) {
    if (busy) return;
    setupSubscriptionOptions();
    editing = sub?.id ?? null;
    const form = element("project-subscription-form");
    form.reset();
    if (sub) {
      for (const field of ["name", "amount", "frequency", "account_id"]) {
        form.elements[field].value = sub[field];
      }
      form.elements.due.value = sub.next_due;
    }
    const action = sub ? "Editar suscripción" : "Agregar suscripción";
    element("project-subscription-editor-title").textContent = action;
    element("project-save-sub").textContent = sub ? "Guardar cambios" : "Guardar suscripción";
    element("project-due-label").textContent = sub ? "Próximo vencimiento" : "Primer vencimiento pendiente";
    element("project-editor-pay").hidden = !sub;
    error();
    element("project-subscription-editor").showModal();
  }

  function render(project) {
    element("project-name").textContent = project.name;
    const description = element("project-description");
    description.textContent = project.description || "";
    description.hidden = !project.description;
    for (const key of ["income", "expenses", "balance"]) {
      element(`project-${key}`).textContent = money(project[key]);
    }
    element("project-result-label").textContent = project.balance > 0 ? "Ganancia"
      : project.balance < 0 ? "Pérdida" : "Resultado";
    element("project-balance").classList.toggle("amount-in", project.balance > 0);
    const pending = element("project-pending");
    element("project-period").options[0].textContent = `Este mes · ${mesLargo(project.month_start)}`;
    pending.hidden = !project.pending_this_month;
    pending.textContent = `Pendiente en ${mesLargo(project.month_start)} · ${money(project.pending_this_month)}`;
    subscriptions = project.subscriptions;
    const activeCount = subscriptions.filter((sub) => !sub.cancelled).length;
    element("project-open-subscriptions").textContent = `Suscripciones (${activeCount})`;
    const list = element("project-subscriptions");
    const focused = document.activeElement.closest("[data-sub]");
    element("project-subscription-actions").hidePopover();
    list.innerHTML = subscriptions.map((sub) => {
      const days = sub.days_until_due;
      const tone = sub.cancelled ? "" : days < 0 ? "tag-rojo" : days <= 5 ? "tag-amarillo" : "";
      const status = sub.cancelled ? "Cancelada" : days < 0 ? "Vencida"
        : days === 0 ? "Vence hoy" : days <= 5 ? "Por vencer" : "Activa";
      return `<tr id="suscripcion-${sub.id}" tabindex="-1">
        <th scope="row" class="project-subscription-name" title="${esc(sub.name)}">${esc(sub.name)}</th>
        <td class="amount">${money(sub.amount)}</td>
        <td><time datetime="${sub.next_due}">${sub.cancelled ? "—" : fmtDMY(sub.next_due)}</time></td>
        <td><span class="project-status ${tone}">${status}</span></td>
        <td class="project-subscription-menu-cell">${sub.cancelled ? "" : `
          <button type="button" data-sub="${sub.id}" class="btn btn-ghost btn-sm project-subscription-menu"
            aria-label="Acciones de ${esc(sub.name)}" aria-expanded="false"
            aria-controls="project-subscription-actions">⋯</button>`}</td>
      </tr>`;
    }).join("") || '<tr><td colspan="5" class="muted">Todavía no hay suscripciones.</td></tr>';
    if (focused) list.querySelector(`[data-sub="${focused.dataset.sub}"]`)?.focus({ preventScroll: true });
  }

  function openSubscriptions() {
    const modal = element("project-subscription-dialog");
    if (!modal.open) modal.showModal();
  }

  async function load() {
    error();
    const projectId = selected;
    const period = element("project-period").value;
    try {
      const data = await api(projectId ? `${root}/${projectId}?periodo=${period}` : root);
      if (selected !== projectId || element("project-period").value !== period) return;
      if (projectId) {
        render(data);
      } else {
        element("project-list").innerHTML = data.map((item) =>
          `<li><button type="button" class="btn btn-ghost project-link" data-project="${item.id}">
            <span class="project-row-summary"><strong>${esc(item.name)}</strong>
              ${item.description ? `<small class="muted">${esc(item.description)}</small>` : ""}
            </span>
            ${item.created_on ? `<time class="muted" datetime="${item.created_on}">${fmtDMY(item.created_on)}</time>` : ""}
            <span aria-hidden="true">→</span>
          </button></li>`).join("") || '<li class="muted">Todavía no hay proyectos.</li>';
      }
      element("project-index").hidden = !!projectId;
      element("project-detail").hidden = !projectId;
      if (projectId && focusSubscription) {
        openSubscriptions();
        element(`suscripcion-${focusSubscription}`)?.focus();
        focusSubscription = null;
      }
    } catch (err) {
      if (selected === projectId) error(err.message);
    }
  }

  async function mutate(button, operation) {
    if (busy) return;
    busy = true;
    button.disabled = true;
    error();
    try {
      await operation();
      await load();
    } catch (err) {
      error(err.message);
    } finally {
      busy = false;
      button.disabled = false;
    }
  }

  function wireForm(id, submit) {
    element(id).addEventListener("submit", (event) => {
      event.preventDefault();
      const form = event.currentTarget;
      const fields = Object.fromEntries(new FormData(form));
      mutate(form.querySelector("[type=submit]"), () => submit(fields, form));
    });
  }

  async function refreshLedger() {
    await refresh({ withProjects: false }).catch(() => setOnline(false));
  }

  function openFromLink(projectId, subId) {
    element("project-period").value = "mes";
    selected = projectId;
    focusSubscription = subId;
    showView("proyectos");
  }

  function init() {
    element("project-period").addEventListener("change", load);
    const createDialog = element("project-create-dialog");
    const createForm = element("project-create");
    element("project-add").addEventListener("click", () => {
      if (busy) return;
      createForm.reset();
      createForm.elements.created_on.value = state.dias.hoy || "";
      error();
      createDialog.showModal();
    });
    element("project-create-cancel").addEventListener("click", () => {
      if (!busy) createDialog.close();
    });
    createDialog.addEventListener("cancel", (event) => { if (busy) event.preventDefault(); });
    createDialog.addEventListener("click", (event) => {
      if (!busy) closeDialogOnBackdrop(event);
    });
    wireForm("project-create", async (data) => {
      const result = await api(root, jsonReq("POST", data));
      state.catalogos.proyectos.push({ id: result.id, nombre: result.name });
      state.catalogos.proyectos.sort((a, b) => a.nombre.localeCompare(b.nombre, "es"));
      populateForm();
      createDialog.close();
      showToast("Proyecto creado");
    });
    element("project-list").addEventListener("click", (event) => {
      const item = event.target.closest("[data-project]");
      if (!item || busy) return;
      element("project-period").value = "mes";
      selected = Number(item.dataset.project);
      load();
    });
    element("project-back").addEventListener("click", () => {
      if (busy) return;
      selected = null;
      load();
    });
    wireForm("project-subscription-form", async (data) => {
      const base = `${root}/${selected}/suscripciones`;
      const { due, ...fields } = data;
      if (editing) {
        await api(`${base}/${editing}`, jsonReq("PUT", { ...fields, next_due: due }));
        showToast("Suscripción actualizada");
      } else {
        await api(base, jsonReq("POST", { ...fields, first_due: due }));
        showToast("Suscripción agregada");
      }
      element("project-subscription-editor").close();
    });
    const editor = element("project-subscription-editor");
    element("project-add-subscription").addEventListener("click", () => openSubscriptionEditor());
    element("project-close-subscription-editor").addEventListener("click", () => {
      if (!busy) editor.close();
    });
    editor.addEventListener("cancel", (event) => { if (busy) event.preventDefault(); });
    element("project-open-subscriptions").addEventListener("click", openSubscriptions);
    const subscriptionDialog = element("project-subscription-dialog");
    subscriptionDialog.addEventListener("click", closeDialogOnBackdrop);
    subscriptionDialog.addEventListener("close", () => error());

    const cancelDialog = element("project-cancel-dialog");
    let cancelPayment = null;
    cancelDialog.addEventListener("close", () => {
      if (cancelDialog.returnValue === "cancel") cancelPayment?.();
      cancelPayment = null;
    });

    const dialog = element("project-pay-dialog");
    const payForm = element("project-pay-form");
    const payError = element("project-pay-error");
    const payButton = payForm.querySelector("[type=submit]");
    element("project-pay-close").addEventListener("click", () => { if (!busy) dialog.close(); });
    dialog.addEventListener("cancel", (event) => { if (busy) event.preventDefault(); });
    payForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (busy || !paying) return;
      busy = true;
      payButton.disabled = true;
      payError.hidden = true;
      try {
        await api(paying.path, jsonReq("POST", {
          due: paying.due, paid_on: payForm.elements.paid_on.value,
        }));
        dialog.close();
        if (editor.open) editor.close();
        await refreshLedger();
        await load();
        showToast("Pago registrado");
      } catch (err) {
        payError.textContent = err.message;
        payError.hidden = false;
      } finally {
        busy = false;
        payButton.disabled = false;
      }
    });
    function openPayment(sub) {
      paying = { path: `${root}/${selected}/suscripciones/${sub.id}/pago`, due: sub.next_due };
      const account = state.catalogos.cuentas.find((item) => item.id === sub.account_id);
      element("project-pay-summary").textContent =
        `${sub.name} · ${money(sub.amount)} · ${account?.nombre || "Cuenta inactiva"} · Inversión · Vence el ${fmtDMY(sub.next_due)}`;
      payForm.elements.paid_on.value = state.dias.hoy;
      payForm.elements.paid_on.max = state.dias.hoy;
      payError.hidden = true;
      dialog.showModal();
    }

    element("project-editor-pay").addEventListener("click", () => {
      const sub = subscriptions.find((item) => item.id === editing);
      if (sub && !sub.cancelled && !busy) openPayment(sub);
    });

    const menu = element("project-subscription-actions");
    let menuTrigger = null;
    menu.addEventListener("toggle", () => {
      if (menu.matches(":popover-open")) return;
      menuTrigger?.setAttribute("aria-expanded", "false");
      if (menu.contains(document.activeElement)) menuTrigger?.focus();
    });
    element("project-subscriptions").addEventListener("click", (event) => {
      const trigger = event.target.closest("[data-sub]");
      if (!trigger || busy) return;
      const sub = subscriptions.find((item) => item.id === Number(trigger.dataset.sub));
      if (!sub || sub.cancelled) return;
      if (menu.matches(":popover-open")) menu.hidePopover();
      menuTrigger?.setAttribute("aria-expanded", "false");
      menuTrigger = trigger;
      menu.querySelector('[data-action="pay"]').hidden = sub.days_until_due >= 0;
      trigger.setAttribute("aria-expanded", "true");
      menu.showPopover();
      const anchor = trigger.getBoundingClientRect();
      const { width, height } = menu.getBoundingClientRect();
      menu.style.left = `${Math.max(8, anchor.right - width)}px`;
      const top = anchor.bottom + height + 12 <= document.documentElement.clientHeight
        ? anchor.bottom + 4 : Math.max(8, anchor.top - height - 4);
      menu.style.top = `${top}px`;
      menu.querySelector("button:not([hidden])").focus();
    });

    menu.addEventListener("click", (event) => {
      const action = event.target.closest("[data-action]")?.dataset.action;
      const trigger = menuTrigger;
      const sub = subscriptions.find((item) => item.id === Number(trigger?.dataset.sub));
      if (!action || !sub || sub.cancelled || busy) return;
      menu.hidePopover();
      trigger.focus();
      if (action === "edit") {
        openSubscriptionEditor(sub);
        return;
      }
      if (action === "pay") {
        if (sub.days_until_due < 0) openPayment(sub);
        return;
      }
      const path = `${root}/${selected}/suscripciones/${sub.id}/cancelacion`;
      cancelPayment = () => mutate(trigger, async () => {
        await api(path, { method: "POST" });
        showToast("Suscripción cancelada");
      });
      element("project-cancel-summary").textContent =
        `Se detendrán las renovaciones y los avisos de ${sub.name}.`;
      cancelDialog.returnValue = "";
      cancelDialog.showModal();
    });

    element("project-subscription-dialog").addEventListener("scroll", () => menu.hidePopover());
    element("project-subscription-dialog").querySelector(".project-subscription-table-wrap")
      .addEventListener("scroll", () => menu.hidePopover());
  }

  return { init, load, openFromLink };
})();
