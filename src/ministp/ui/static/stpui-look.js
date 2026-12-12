// 모양 (새 모양 calm / 예전 모양): 그리기 전에 정해요. 이 브라우저에서 '예전 모양으로 보기'를 골랐으면 한 겹(stpui-calm.css)을 꺼요.
// CSP(default-src 'self') 때문에 페이지 안에 쓰지 않고 파일로 둬요.
try { if (localStorage.getItem("stpui.look") === "classic") document.documentElement.removeAttribute("data-look"); } catch (e) { /* private window */ }
