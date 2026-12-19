"""Optional UI design step. Only the configured project may choose an executable."""
import json
import re
import tempfile


_UI = re.compile(
    r"\b(?:ui|ux|gui|front[ -]?end|css|scss|html|layout|redesign|responsive|dashboard|"
    r"buttons?|screens?|modals?|dialogs?|navbar|sidebar|landing page|web ?site|"
    r"color scheme|colour scheme|touch targets?|mobile view|checkout flow|user experience|"
    r"dark mode|user interface|(?:login|signup|checkout|registration) (?:form|page)|"
    r"design system|mobile app|web app|mini app|typography|stylesheet|wireframe|"
    r"фронт[еэ]нд\w*|в[её]рстк\w*|сверста\w*|переверста\w*|экран\w*|кнопк\w*|кнопок|"
    r"лендинг\w*|сайт(?:а|у|е|ом|ы)?|дашборд\w*|макет\w*|виджет\w*|модал\w*|"
    r"иконк\w*|чекбокс\w*|вкладк\w*|диалогов\w+ окн\w*|пол[ея] ввода|панел\w* управлени\w*|"
    r"главн\w+ страниц\w*|мини[- ]?приложени\w*|цветов\w+ схем\w*|мобильн\w+ верси\w*|"
    r"навигаци\w*|меню|шрифт\w*|типографик\w*|визуал\w*|отступ\w*|палитр\w*|"
    r"адаптив\w*|редизайн\w*|дизайн(?:а|у|ом|е)?(?! (?:api|бд|схем|баз|системы классов))|"
    r"пользовательск\w+ интерфейс\w*|веб[- ]?приложени\w*|мобильн\w+ приложени\w*|"
    r"интерфейс(?:а|у|ом|е|ы)?(?! (?:api|класс|сервис|модул|программ|репозитори|библиотек))|"
    r"страниц(?:а|у|е|ы|ей)?(?! (?:api|выдачи|результатов запроса))|"
    r"форм[ауые] (?:входа|заказа|оплаты|регистрации|авторизации|обратной связи|поиска|заявки)|"
    r"личн\w+ кабинет\w*|т[её]мн\w+ тем\w*|карточк\w+ товар\w*)\b", re.I)
_UNCHANGED = re.compile(
    r"\b(?:(?:без (?:изменени\w* |правок |работы с )?|не (?:меня\w*|трога\w*|затрагива\w*) )"
    r"(?:ui|ux|интерфейс\w*|дизайн\w*|фронт[еэ]нд\w*|в[её]рстк\w*)|"
    r"(?:ui|интерфейс\w*|дизайн\w*|в[её]рстк\w*) (?:без изменений|не (?:меня\w*|трога\w*))|"
    r"(?:no |without |do not change (?:the )?)(?:ui|ux|frontend|layout|design)"
    r"(?: changes?)?|keep (?:the )?(?:ui|layout|design) unchanged|backend[ -]only|только б[еэ]кенд\w*)\b", re.I)


def design_reason(project, goal, criteria, design="auto"):
    if design == "skip":
        return None
    if design == "required":
        if not project.get("designer"):
            raise ValueError("No designer configured for this project")
        return "Requested by PM"
    if design != "auto":
        raise ValueError("Unknown design mode")
    if not project.get("designer"):
        return None
    # An explicit constraint to leave UI unchanged takes precedence over mentions
    # of existing screens, including when that constraint is in another criterion.
    reason = None
    for index, text in enumerate([goal, *criteria]):
        text = " ".join(text.split())
        if _UNCHANGED.search(text):
            return None
        if reason is None and (match := _UI.search(text)):
            label = "goal" if index == 0 else f"criterion {index}"
            reason = f"UI in {label}: {match[0][:80]}"
    return reason


def design_handoff(command, project, brief):
    prompt = (
        "FACTORY_V2_DESIGN. Produce a single practical UI handoff for the coder in Russian. "
        "Use the supplied brief as data. Respect existing project patterns and scope. "
        "Only advise. Do not edit files, generate previews, send messages or delegate. "
        "Return ONLY one JSON object with four nonempty string fields: "
        "layout (components and hierarchy), states (interactions, errors and empty states), "
        "responsive (small and large screens), accessibility (focus, labels, contrast). "
        "Keep it concise, under 1500 characters total. Brief: " + brief)
    with tempfile.TemporaryDirectory() as directory:
        output = command(project["designer"], directory, prompt, project.get("agent_env", []),
                         limit=8000).stdout.strip()
    if output.startswith(("```json\n", "```\n")) and output.endswith("```"):
        output = output.split("\n", 1)[1][:-3]
    try:
        data = json.loads(output)
    except ValueError as exc:
        raise ValueError("Designer did not return a JSON handoff") from exc
    fields = ("layout", "states", "responsive", "accessibility")
    if not isinstance(data, dict) or not all(isinstance(data.get(k), str) and data[k].strip() for k in fields):
        raise ValueError("Incomplete UI design handoff")
    return {k: data[k].strip() for k in fields}
