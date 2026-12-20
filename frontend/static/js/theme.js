// ════ Theme Toggle (T-UX1) — extracted from the inline block in index.html (#232).
// Icon swap is CSS-driven (.icon-sun/.icon-moon). Plain non-module script,
// loaded at the same position as the old inline copy (end of <body>, before
// the app.js module).
(function() {
    const KEY = 'ethos-theme';
    const html = document.documentElement;
    function applyTheme(theme) {
        if (theme === 'dark') {
            html.classList.add('dark');
            html.classList.remove('light');
            localStorage.setItem(KEY, 'dark');
        } else {
            html.classList.add('light');
            html.classList.remove('dark');
            localStorage.setItem(KEY, 'light');
        }
    }
    const saved = localStorage.getItem(KEY);
    applyTheme(saved === 'dark' ? 'dark' : 'light');
    window.toggleTheme = function() {
        const isLight = html.classList.contains('light');
        applyTheme(isLight ? 'dark' : 'light');
    };
})();
