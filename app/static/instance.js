(() => {
  const typeParagraphs = (root) => {
    const paragraphs = root.querySelectorAll("[data-typewriter]");
    paragraphs.forEach((paragraph, index) => {
      const original = paragraph.textContent;
      paragraph.textContent = "";
      paragraph.classList.add("typewriter-line");
      let position = 0;
      const write = () => {
        if (position < original.length) {
          paragraph.textContent += original[position++];
          window.setTimeout(write, 14);
        }
      };
      window.setTimeout(write, index * 180);
    });
  };

  const bindAnalyze = () => {
    const button = document.getElementById("analyze-button");
    if (!button || button.dataset.bound === "true") return;
    button.dataset.bound = "true";
    button.addEventListener("click", async () => {
      const target = document.getElementById("recommendation-result");
      const loading = document.getElementById("analyze-loading");
      button.disabled = true;
      button.textContent = "Analyzing…";
      if (loading) loading.classList.add("is-visible");
      try {
        const response = await fetch(button.dataset.analyzeUrl, {
          method: "POST",
          headers: {"HX-Request": "true", "Accept": "text/html"},
        });
        const html = await response.text();
        if (!response.ok) throw new Error(`Analysis request failed (${response.status})`);
        target.innerHTML = html;
        typeParagraphs(target);
      } catch (error) {
        target.innerHTML = "";
        const alert = document.createElement("div");
        alert.className = "alert-error";
        alert.innerHTML = "<strong>AI analysis unavailable:</strong> ";
        alert.append(document.createTextNode(error.message));
        target.append(alert);
      } finally {
        button.disabled = false;
        button.textContent = "Analyze with AI";
        if (loading) loading.classList.remove("is-visible");
      }
    });
  };

  document.addEventListener("DOMContentLoaded", bindAnalyze);
  document.addEventListener("htmx:afterSwap", (event) => {
    bindAnalyze();
    typeParagraphs(event.target);
  });
})();
