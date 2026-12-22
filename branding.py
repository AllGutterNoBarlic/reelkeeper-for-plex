"""The app's name, logo and colors, read from the folder "brand".

A copy of that folder called "mybrand" is used instead, so your own copy can look different. Git ignores it.
"""
import html
import json
import os
import re
import sys
import urllib.parse

HERE = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__)))


def load(folder):
    with open(os.path.join(folder, 'brand.json'), encoding='utf-8-sig') as f:
        brand = json.load(f)
    with open(os.path.join(folder, 'logo.svg'), encoding='utf-8-sig') as f:
        brand['logo'] = 'data:image/svg+xml,' + urllib.parse.quote(f.read())
    brand['icon'] = os.path.join(folder, 'app.ico')
    return brand


def page(brand):
    """index.html with the name, logo and colors filled in."""
    fill = {'NAME': html.escape(brand['name']), 'TITLE': html.escape(brand['title']), 'LOGO': brand['logo'],
            'ACCENT': ', '.join(brand['accent']), 'ON_ACCENT': ', '.join(brand['on_accent'])}
    with open(os.path.join(HERE, 'index.html'), encoding='utf-8') as f:
        return re.sub('%([A-Z_]+)%', lambda m: fill[m[1]], f.read()).encode()


BRAND = load(next(p for p in (os.path.join(HERE, 'mybrand'), os.path.join(HERE, 'brand')) if os.path.isdir(p)))
NAME, TITLE = BRAND['name'], BRAND['title']
