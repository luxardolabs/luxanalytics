# Design

The dashboard's visual decisions. The values are the Tailwind tokens in `tailwind.config.js` and `app/static/css/input.css`; `.luxarch.toml` (`[design]`, `[color_tokens]`) holds the templates to them. Forms, buttons, navigation and page structure come from the fleet's macro library (`app/templates/web/macros/library/`), which draws with these tokens alone.

- **Dark only**, on warm grey surfaces: the page `#121212`, a card or field `#282828` (`surface`), a raised or hovered one and every line `#3f3f3f` (`surface-2`, `border`).
- **One neutral family, slate.** Text is white (`fg`), quieter text `slate-300` (`fg-muted`), the faintest `slate-400` (`fg-subtle`): at least 4.5:1 on the page and on a card.
- **Orange `#ffa500` is the brand** (`accent`): the main button, the current page, the focus ring. Text on it is `slate-900`, because white is 2:1.
- **Colour means a state:** `green-400` success, `amber-400` warning, `red-600` with white text for the button that destroys (`danger`).
- **Error text is `red-400`** (`danger-text`), a token of its own: `red-600` as text on a card is 3:1, under the 4.5:1 that text needs.
- **A state's or a chart's colour is written in `macros/`**, never in a page.
