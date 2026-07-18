#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build a complete Quran-centered Tafsir Muqatil dataset with Sorani translation.

Source: OpenITI pre-clean text of Tafsir Muqatil, selected because it preserves
explicit Quran passage ranges (surah.ayah-start/end) for reliable verse mapping.
The generated package contains one record for each of the 6,236 Quran verses.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import random
import re
import shutil
import sys
import threading
