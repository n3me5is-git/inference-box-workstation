"use strict";

(() => {
  const base = document.currentScript.dataset.base;
  const engineRoutes = /^\/(?:props|models|slots|health|tokenize|detokenize|apply-template|completion|v1\/(?:models|chat\/completions|completions))$/;
  const send = window.fetch.bind(window);
  window.fetch = (input, options) => {
    const isRequest = input instanceof Request;
    const url = new URL(isRequest ? input.url : input, document.baseURI);
    const scoped = url.pathname.startsWith(base);
    const route = scoped ? "/" + url.pathname.slice(base.length) : url.pathname;
    if (url.origin === location.origin && engineRoutes.test(route)) {
      if (!scoped) url.pathname = base + route.slice(1);
      const headers = new Headers(options?.headers || (isRequest ? input.headers : undefined));
      headers.set("X-Inference-Box", "settings");
      return send(isRequest ? new Request(url, input) : url, {...options, headers});
    }
    return send(input, options);
  };
})();
