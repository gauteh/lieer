# Regular non-TTY drop-in replacement for tqdm
#
# Copyright © 2020  Gaute Hope <eg@gaute.vetsj.com>
#
# This file is part of Lieer.
#
# Lieer is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

from __future__ import annotations

import time
from math import floor
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import Any


class tqdm:
    def __init__(
        self, iterable=None, leave=True, total=None, desc="", *args, **kwargs
    ) -> None:
        self.desc = desc
        self.args = args
        self.kwargs = kwargs

        if total is not None:
            print(desc, f"({total})", "...", end="", flush=True)
        else:
            print(desc, "...", end="", flush=True)

        self.start = time.perf_counter()
        self.it = 0

        if iterable is not None:
            self.iterable = (i for i in iterable)

    def __next__(self) -> Any:
        if self.iterable is not None:
            self.update(1)

            try:
                return next(self.iterable)
            except StopIteration:
                self.close()
                raise
        else:
            raise StopIteration

    def __iter__(self) -> tqdm:
        return self

    def update(self, n, *args) -> None:
        self.it += n

        INTERVAL = 10

        if self.it % INTERVAL == 0:
            print(".", end="", flush=True)

    def set_description(self, *args, **kwargs) -> None:
        pass

    def close(self) -> None:
        self.end = time.perf_counter()
        print("done:", self.it, "its in", self.pp_duration(self.end - self.start))

    def pp_duration(self, d: float) -> str:
        dys = floor(d / (24 * 60 * 60))
        d = d - (dys * 24 * 60 * 60)

        h = floor(d / (60 * 60))
        d = d - (h * 60 * 60)

        m = floor(d / 60)
        d = d - (m * 60)

        s = d

        o = ""
        above = False
        if dys > 0:
            o = f"{dys}d-"
            above = True

        if above or h > 0:
            o = o + f"{h:02d}h:"
            above = True

        if above or m > 0:
            o = o + f"{m:02d}m:"
            above = True

        o = o + f"{s:06.3f}s"

        return o
