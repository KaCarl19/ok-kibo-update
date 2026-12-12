import re

from ok import BaseTask

from src.kibo.game_locale import LocaleOCR


class MyBaseTask(LocaleOCR, BaseTask):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)




