"use strict";
// Atalhos de prazo: data local, sem passar por fuso.
document.querySelectorAll("[data-atalhos]").forEach(function (caixa) {
  caixa.hidden = false;
  caixa.addEventListener("click", function (e) {
    const dias = e.target.dataset.dias;
    if (!dias) return;
    const d = new Date(caixa.dataset.hoje + "T12:00:00Z");
    d.setUTCDate(d.getUTCDate() + Number(dias));
    document.getElementById(caixa.dataset.atalhos).value = d.toISOString().slice(0, 10);
  });
});

// Rotina: grava o item sem recarregar. Sem JavaScript, o formulário segue normal.
document.querySelectorAll("form[data-item]").forEach(function (form) {
  const estado = form.querySelector(".estado");
  form.addEventListener("submit", async function (e) {
    e.preventDefault();
    estado.textContent = "Salvando…";
    estado.classList.remove("vencido");
    const botao = form.querySelector("button");
    botao.disabled = true;
    try {
      const r = await fetch(form.action, {
        method: "POST", body: new URLSearchParams(new FormData(form)), headers: { "X-Requisicao": "fetch" }
      });
      const j = await r.json();
      if (!j.ok) throw new Error(j.erro);
      estado.textContent = "Resposta salva.";
      document.getElementById("contagem").textContent = j.respondidos;
      document.getElementById("progresso").value = j.respondidos;
      const link = form.parentElement.querySelector(".pede-ocorrencia");
      if (link) link.hidden = form.elements.resposta.value !== "problema";
    } catch (erro) {
      estado.classList.add("vencido");
      estado.textContent = erro instanceof SyntaxError || erro instanceof TypeError
        ? "Não foi possível salvar. Atualize a página e tente de novo." : erro.message;
    } finally {
      botao.disabled = false;
    }
  });
});
