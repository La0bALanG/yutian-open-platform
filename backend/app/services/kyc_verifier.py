"""誉天开放平台 — 个人实名认证校验器（严格实现 GB 11643-1999 身份证校验与敏感信息脱敏）。"""
from datetime import datetime  # 用于将身份证中的 8 位出生日期解析为真实日历日期并比对当前时间
import hashlib  # 用于对身份证号计算不可逆 SHA-256 哈希，防止同一身份重复绑定多个账号
import re  # 用于正则校验身份证结构、手机号与中文姓名格式

# GB 11643-1999 国家标准：身份证前 17 位对应的位置加权系数（权重公式为 2^(17-i) mod 11）
_WEIGHTS = [7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2]
# 加权和模 11 的余数（0~10）依次映射到第 18 位校验字符，其中余数 2 对应字母 X
_CHECK_CODES = "10X98765432"


# 身份证三层校验函数：返回 (是否通过, 失败原因说明) 二元组
def validate_cn_id_card(id_card: str) -> tuple[bool, str]:
    """校验中国大陆 18 位公民身份号码的格式、出生日期及第 18 位校验码。"""
    s = id_card.strip().upper()  # 去除首尾空白并将末尾小写 x 统一转为大写 X
    # 第 1 层正则校验：6 位行政区划码（首位 1~9）+ 8 位出生日期（19xx/20xx）+ 3 位顺序码 + 1 位校验码（数字或 X）
    if not re.fullmatch(r"[1-9]\d{5}(19|20)\d{2}(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])\d{3}[\dX]", s):
        return False, "身份证号格式不合法（需为 18 位标准居民身份证号）"  # 基础结构不合法，直接拦截
    # 第 2 层日历校验：解析第 7~14 位出生年月日，排除如 2 月 30 日、4 月 31 日等伪造日期
    try:
        dob = datetime.strptime(s[6:14], "%Y%m%d")  # 严格按 YYYYMMDD 格式解析为日期对象
        if dob > datetime.now():  # 出生日期不得晚于当前系统时间
            return False, "身份证出生日期不能晚于当前日期"
    except ValueError:  # 无法解析为合法日历日期时捕获 ValueError
        return False, "身份证号中的出生日期无效"
    # 第 3 层国标数学校验：前 17 位数字逐位乘以对应加权因子并求和
    total = sum(int(s[i]) * _WEIGHTS[i] for i in range(17))
    expected = _CHECK_CODES[total % 11]  # 对加权和取模 11，查表得到期望的第 18 位校验码
    if s[17] != expected:  # 实际第 18 位与国标计算值不符时拦截
        return False, f"身份证第 18 位校验码不匹配（期望 {expected}）"
    return True, ""  # 三层校验全部通过，返回 True 与空错误信息


# 手机号正则校验函数：首位为 1，第二位为 3~9，后接 9 位数字，共 11 位
def validate_phone(phone: str) -> bool:
    """校验中国大陆 11 位手机号格式。"""
    return bool(re.fullmatch(r"1[3-9]\d{9}", phone.strip()))  # 全串匹配返回布尔值


# 真实姓名校验函数：仅允许 2~20 位简体/繁体汉字及少数民族姓名间隔号“·”
def validate_real_name(name: str) -> bool:
    """校验真实姓名长度与字符合法性（2~20 位中文或含间隔号）。"""
    return bool(re.fullmatch(r"[\u4e00-\u9fa5·]{2,20}", name.strip()))  # 拦截英文、数字与非法符号


# 身份证号展示脱敏函数：保护个人敏感信息，仅保留头尾各 4 位明文
def mask_id_card(id_card: str) -> str:
    """身份证号脱敏：仅保留前 4 位与后 4 位。"""
    s = id_card.strip().upper()  # 标准化去空格并大写末尾 X
    return f"{s[:4]}{'*' * 10}{s[-4:]}"  # 中间 10 位用星号掩码替换，如 4201**********1234


# 手机号展示脱敏函数：隐藏中间 4 位号段，仅保留前 3 位运营商号段与后 4 位尾号
def mask_phone(phone: str) -> str:
    """手机号脱敏：仅保留前 3 位与后 4 位。"""
    s = phone.strip()  # 去除首尾空白字符
    return f"{s[:3]}****{s[-4:]}"  # 拼装脱敏手机号，如 138****8888


# 身份证号唯一性哈希函数：不可逆摘要既支持数据库唯一索引防重，又避免存明文证件号
def hash_id_card(id_card: str) -> str:
    """对标准化后的身份证号求 SHA-256 哈希，用于唯一性防重检查。"""
    return hashlib.sha256(id_card.strip().upper().encode("utf-8")).hexdigest()  # 标准化后计算 64 位十六进制 SHA-256 摘要
