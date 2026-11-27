// Start the same fetch the app will consume while its main bundle is loading.
// A legacy fragment can select a different tab even when the path is "/".
if (!location.hash && /^\/(?:overview(?:\/|$)|review(?:\/|$)|$)/.test(location.pathname)
    && !document.getElementById("app")?.hasChildNodes()) {
  const preload = document.createElement("link");
  preload.rel = "preload";
  preload.as = "fetch";
  preload.crossOrigin = "anonymous";
  preload.href = document.currentScript.dataset.preview;
  document.head.append(preload);
}
