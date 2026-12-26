_LABELS = {"cpu": "CPU", "chart-column": "Chart"}
# (id, label); the dashboard draws the glyph by the id.
AGENT_ICONS = tuple((icon, _LABELS.get(icon, icon.replace("-", " ").capitalize())) for icon in (
    "bot brain sparkles zap rocket flame ghost cat dog bird fish bug cpu terminal code pen-tool megaphone calculator "
    "chart-column database search globe shield wrench triangle circle square lightbulb flag hand").split())
