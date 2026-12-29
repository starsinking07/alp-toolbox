# -*- coding: utf-8 -*-
"""Validation and contrast checks for AI-generated alp-theme/v1 theme pack proposals."""
from __future__ import annotations

import json
import ntpath
import uuid

from brb02.config import valid_theme_id
from brb02.gui.theme import appearance_colors
from brb02.gui.theme_store import (
    BASES,
    CARD_STYLES,
    CHART_KEYS,
    CONTRACT,
    PALETTE_KEYS,
    ThemeError,
    parse_theme_manifest,
    theme_color,
    theme_text,
)

from .schema import ChangeProposal, DiffRow, invalid_proposal


def _contrast_ratio(c1: str, c2: str) -> float | None:
    def _lum(color: str) -> float | None:
        s = str(color or '').strip()
        if not s.startswith('#'):
            return None
        if len(s) == 9:
            s = '#' + s[3:]
        if len(s) != 7:
            return None
        try:
            rgb = [int(s[i:i + 2], 16) / 255.0 for i in (1, 3, 5)]
        except ValueError:
            return None
        lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
        return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]

    l1, l2 = _lum(c1), _lum(c2)
    if l1 is None or l2 is None:
        return None
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def _build_theme_proposal(args: dict, cfg) -> ChangeProposal:
    summary = str(args.get('summary') or '生成并应用 AI 外观主题').strip()
    try:
        theme_id = str(args.get('id') or '').strip().lower()
        if not valid_theme_id(theme_id) or ntpath.isreserved(theme_id):
            raise ValueError('主题 id 仅允许小写字母、数字、短横线或下划线')
        name = theme_text(args.get('name'), 'name', 80)
        base = str(args.get('base') or '').strip().lower()
        if base not in BASES:
            raise ValueError('base 须为 light 或 dark')
        card_style = str(args.get('card_style') or '').strip().lower()
        if card_style not in CARD_STYLES:
            raise ValueError('card_style 须为 solid / soft / liquid')
        author = theme_text(args.get('author') or 'Alp AI 助手', 'author', 80)
        description = theme_text(args.get('description') or summary, 'description', 512, optional=True)
        raw_palette = args.get('palette')
        if not isinstance(raw_palette, dict) or not raw_palette:
            raise ValueError('palette 不能为空')
        palette = {k: theme_color(v) for k, v in raw_palette.items() if k in PALETTE_KEYS}
        if not palette:
            raise ValueError('palette 未包含任何有效 alp-theme/v1 配色键')
        chart = {k: theme_color(v) for k, v in (args.get('chart') or {}).items() if k in CHART_KEYS} if isinstance(args.get('chart'), dict) else {}
        manifest: dict = {
            'contract': CONTRACT, 'id': theme_id, 'name': name, 'version': '1.0.0',
            'author': author, 'description': description, 'base': base, 'card_style': card_style,
            'palette': palette,
        }
        if chart:
            manifest['chart'] = chart
        parse_theme_manifest(json.dumps(manifest, ensure_ascii=False, indent=2).encode('utf-8'))
    except (ThemeError, TypeError, ValueError) as exc:
        return invalid_proposal('theme', 'AI 主题包提案（规范校验未通过）', summary, str(exc))

    defaults = appearance_colors(base == 'dark', 'default', liquid=(card_style == 'liquid'))
    fg = palette.get('fg', defaults['fg'])
    card = palette.get('card', defaults['card'])
    bg = palette.get('bg', defaults['bg'])
    primary = palette.get('primary', defaults['primary'])
    warnings: list[str] = []
    ratio = _contrast_ratio(fg, card)
    if ratio is not None and ratio < 3.0:
        return invalid_proposal(
            'theme',
            'AI 主题包提案（对比度过低）',
            summary,
            f'正文色 {fg} 与卡片底色 {card} 对比度仅 {ratio:.1f}:1，文字难以辨认，已拦截。',
        )
    if ratio is not None and ratio < 4.5:
        warnings.append(f'正文与卡片对比度偏低（{ratio:.1f}:1），建议确认后按需微调。')

    diffs = [
        DiffRow('主题名称 / ID', getattr(cfg, 'appearance_theme_id', '') or '内置默认', f'{name} ({theme_id})'),
        DiffRow('明暗 / 卡片材质', f'{"深色" if getattr(cfg, "dark", False) else "浅色"} / {getattr(cfg, "appearance_card_style", "solid")}',
                f'{"深色" if base == "dark" else "浅色"} / {card_style}'),
        DiffRow('自定义配色项', '—', f'{len(palette)} 项配色' + (f' + {len(chart)} 项图表色' if chart else '')),
    ]
    return ChangeProposal(
        proposal_id=uuid.uuid4().hex[:10],
        kind='theme',
        title=f'AI 主题包提案：{name}',
        summary=summary,
        diffs=diffs,
        payload={'manifest': manifest, 'theme_id': theme_id},
        preview_colors=[bg, card, primary, fg],
        warnings=warnings,
    )


def check_new_theme(store, theme_id):
    if not valid_theme_id(theme_id) or ntpath.isreserved(theme_id):
        raise ValueError('主题 ID 无效')
    if theme_id in store.scan() or (store.directory / theme_id).exists():
        raise ValueError('该主题 ID 已存在，请改用新的唯一 ID')
