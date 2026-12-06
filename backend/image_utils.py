"""图片上传的真实性校验与安全重编码。

背景：历史实现只按客户端提交的 ``Content-Type`` 判断类型并原样落盘。
``Content-Type`` 完全由客户端决定，抓包改成 ``image/jpeg`` 就能把任意字节
写进上传目录。文件名虽然是随机 UUID、扩展名由服务端映射表决定（所以拿不到
外壳执行），但仍有两种真实危害：

1. 把任意文件（可执行程序、恶意文档）托管在自己域名下做分发；
2. decompression bomb —— 2MB 的 PNG 解压后可达数 GB 像素，一旦有代码去解码
   缩略图就会打爆内存。

这里统一做三件事：读真实格式（不信 Content-Type）、限制解码像素、重编码输出。
重编码会把追加在文件尾部的脚本 / 附加数据整体丢弃（消灭"图片马"）。
"""
from io import BytesIO
import warnings

# 单张图片解码后的像素上限：约 20MP，超过即拒绝（防 decompression bomb）。
MAX_IMAGE_PIXELS = 20_000_000
# 允许的真实格式（由 Pillow 识别，与客户端声明的 MIME 无关）。
ALLOWED_FORMATS = {"JPEG", "PNG", "WEBP", "GIF", "ICO", "BMP"}
# 重编码后的最长边。
MAX_EDGE = 512


class UnsupportedImageError(Exception):
    """文件不是受支持的图片，或解码失败。"""


def normalize_image(
    data: bytes,
    *,
    max_edge: int = MAX_EDGE,
    quality: int = 85,
    output_format: str = "JPEG",
) -> bytes:
    """校验图片真实性并重编码，返回新的字节串。

    :param data: 上传的原始字节。
    :param max_edge: 缩放后的最长边（保持比例）。
    :param quality: JPEG 质量。
    :param output_format: 输出格式，默认 JPEG。
    :return: 重编码后的图片字节。
    :raises UnsupportedImageError: 不是合法图片或格式不在白名单内。
    """
    try:
        from PIL import Image, UnidentifiedImageError
    except ImportError as exc:  # pragma: no cover - 依赖缺失时明确报错
        raise UnsupportedImageError("服务端未安装 Pillow，无法校验图片") from exc

    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    try:
        # Pillow 对「超过 MAX_IMAGE_PIXELS 但不到 2 倍」的图只发 DecompressionBombWarning
        # 而不抛错，默认会被静默忽略。这里把警告提升为异常，让上限真正生效。
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            probe = Image.open(BytesIO(data))
            fmt = (probe.format or "").upper()
            if fmt not in ALLOWED_FORMATS:
                raise UnsupportedImageError(f"不支持的图片格式: {fmt or '未知'}")
            # 显式兜底：警告被第三方配置降级时仍能挡住炸弹
            width, height = probe.size
            if width * height > MAX_IMAGE_PIXELS:
                raise UnsupportedImageError(
                    f"图片像素过多: {width}x{height}={width * height:,}"
                )
            # verify() 会检查文件结构完整性；调用后 probe 不可再用
            probe.verify()
            image = Image.open(BytesIO(data))
            image.load()
    except UnsupportedImageError:
        raise
    except (
        UnidentifiedImageError,
        OSError,
        ValueError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ) as exc:
        raise UnsupportedImageError(f"图片解码失败: {type(exc).__name__}") from exc

    if image.mode not in ("RGB", "L"):
        # 带透明通道的 PNG/WEBP 转 JPEG 需要铺白底，否则透明区会变黑
        if "A" in image.mode or image.mode == "P":
            image = image.convert("RGBA")
            background = Image.new("RGB", image.size, (255, 255, 255))
            background.paste(image, mask=image.split()[-1])
            image = background
        else:
            image = image.convert("RGB")

    if max(image.size) > max_edge:
        image.thumbnail((max_edge, max_edge))

    out = BytesIO()
    image.save(out, format=output_format, quality=quality, optimize=True)
    return out.getvalue()
