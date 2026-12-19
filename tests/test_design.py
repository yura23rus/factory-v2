import unittest

from factory.design import design_reason


class RoutingTests(unittest.TestCase):
    project = {"designer": ["design"]}

    def test_ui_in_goal_or_criteria(self):
        for text in ("Сверстай страницу входа", "Поменяй цвет кнопки", "Обнови меню",
                     "Нужна форма регистрации", "Добавь тёмную тему", "Обнови styles.css",
                     "Improve dashboard layout", "Нужны API и экран заказов", "UI/UX"):
            with self.subTest(text=text):
                self.assertIn("goal", design_reason(self.project, text, []))
                self.assertIn("criterion", design_reason(self.project, "Update", [text]))

    def test_no_designer(self):
        for text in ("Почини API", "Добавь индекс в таблицу БД", "Build the CLI",
                     "Дизайн API", "Исправь интерфейс сервиса", "Новый метод без изменений UI",
                     "Сохрани данные формы, не меняя интерфейс", "Backend only, no UI changes",
                     "Update database before login screen opens, keep UI unchanged"):
            with self.subTest(text=text):
                self.assertIsNone(design_reason(self.project, text, []))
        self.assertIsNone(design_reason({}, "Update UI", []))
        self.assertIsNone(design_reason(self.project, "API для экрана заказов", ["Не менять UI"]))

    def test_pm_override(self):
        self.assertIsNone(design_reason(self.project, "Update UI", [], "skip"))
        self.assertTrue(design_reason(self.project, "Update", [], "required"))
        with self.assertRaises(ValueError):
            design_reason({}, "Update", [], "required")
