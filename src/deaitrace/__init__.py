"""净痕 Studio · PureTrace：本地多模态痕迹净化工作站（开源版）。"""

__app_name__ = "净痕 Studio"
__app_en__ = "PureTrace"
__author__ = "Monster.睿"
__version__ = "4.0.0"

from . import avops, codeops, custom, lexicon, llmops, mediaops, score, textops
from .mediaops import inspect as inspect_file, scrub_image, scrub_office, scrub_pdf
from .score import analyze, report
from .textops import humanize, read_text_file
