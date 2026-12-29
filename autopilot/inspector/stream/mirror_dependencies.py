"""镜像后端启用时校验其 Python 依赖与解码器。"""

from importlib import import_module


class MirrorSetupError(RuntimeError):
    """需要用户处理的本机配置问题，重启同一采集源无法恢复。"""


def load_mirror_module(name: str):
    label = "PyAV（av）" if name == "av" else name
    try:
        return import_module(name)
    except (ImportError, OSError) as exc:
        if isinstance(exc, ModuleNotFoundError) and exc.name == name:
            issue = f"未安装 {label}"
        else:
            issue = f"{label} 加载失败（{exc}）"
        raise MirrorSetupError(
            f'{issue}。请在 IDE 使用的 Python 环境、项目根目录运行 python -m pip install -e ".[mirror]"'
        ) from exc


def create_video_decoder(codec: str):
    av = load_mirror_module("av")
    try:
        return av.CodecContext.create(codec, "r")
    except (ValueError, LookupError, RuntimeError, OSError) as exc:
        raise MirrorSetupError(f"无法创建 {codec} 解码器。请检查当前 PyAV 是否支持该解码器（{exc}）") from exc
