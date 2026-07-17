"""可视化交互组件模块，提供 Matplotlib 图表的交互式工具。"""

import threading
from typing import Callable, Optional

import matplotlib.pyplot as plt
import numpy as np



class DataPicker:  # pylint: disable=too-many-instance-attributes
    """交互式数据点选取工具，支持鼠标和触摸板操作。

    多子图支持：
    当存在多个 DataPicker 实例时，只有最近进行添加/删除操作的 picker
    会响应 'z'（撤销）和 'r'（重做）快捷键。其他 picker 保持其状态不变。

    DataPicker 提供了一个交互式界面，支持多种添加/删除点的方式：
    - 轻点/鼠标左键：添加数据点
    - 长按（0.5秒）/鼠标右键：删除附近的已有数据点
    - 'z' 键：撤销上一步操作（仅激活的 picker 响应）
    - 'r' 键：重做上一步撤销的操作（仅激活的 picker 响应）
    - 'a' 键：切换选取模式（全局生效）
    - 'c' 键：切换坐标标签显示（黑色 -> 隐藏 -> 白色，仅激活的 picker 响应）
    - 'f' 键：强制重新拟合（仅当设置了拟合函数时生效，仅激活的 picker 响应）

    拟合功能：
    通过 set_fitter() 方法配置拟合函数后，当选中的数据点达到最小数量时，
    会自动进行曲线拟合并在图表上显示拟合曲线。拟合结果存储在 namespace 中，
    可通过 namespace['fit_result'] 访问。

    被选中的点会按 x 坐标排序后存储，可通过 get_xy() 方法获取。

    Attributes:
        ax: Matplotlib Axes 对象，用于交互的坐标轴
        mode: 当前模式，'pick' 表示选取模式，'default' 表示默认模式
        coord_display: 坐标标签显示模式，'white'、'black' 或 'hidden'
        points_and_text: 字典，存储选取的点坐标和对应的文本标签
        points: Matplotlib Line2D 对象，显示所有选取的点
        undo_stack: 列表，存储操作历史用于撤销
        redo_stack: 列表，存储撤销的操作用于重做
        long_press_threshold: 长按检测阈值（秒），默认 0.5 秒

    Examples:
        >>> import matplotlib.pyplot as plt
        >>> import numpy as np
        >>> from qulab.visualization.widgets import DataPicker
        >>>
        >>> fig, ax = plt.subplots()
        >>> x = np.linspace(0, 10, 100)
        >>> ax.plot(x, np.sin(x))
        >>>
        >>> picker = DataPicker(ax)  # 创建选取器
        >>> plt.show()  # 显示图表，开始交互选取
        >>>
        >>> # 轻点/左键添加点，长按/右键删除点
        >>> # 'z' 撤销，'r' 重做，'c' 切换坐标显示
        >>>
        >>> x_selected, y_selected = picker.get_xy()
        >>> print(f"选取了 {len(x_selected)} 个点")

    Note:
        - 在 'pick' 模式下，支持轻点/左键添加点，长按/右键删除点
        - 按 'a' 键可在 'pick' 模式和 'default' 模式之间切换
        - 按 'c' 键可在坐标标签的黑色、隐藏、白色三种状态间循环切换（仅激活的 picker 响应）
        - 在 'default' 模式下，鼠标交互恢复正常，不会添加或删除点
        - 撤销/重做仅支持添加和删除操作，不支持模式切换
    """

    # 类变量：跟踪最近操作的 DataPicker 实例
    _active_picker = None

    def __init__(self, ax=None, long_press_threshold=0.5, on_changed=None,
                 initial_points=None):
        """初始化 DataPicker。

        Args:
            ax: Matplotlib Axes 对象，如果为 None 则使用当前坐标轴 plt.gca()
            long_press_threshold: 长按检测阈值（秒），默认 0.5 秒
            on_changed: 数据变化时的回调函数，会在添加点、删除点、撤销、
                重做操作后被调用。函数签名为 `on_changed(picker)`，其中
                picker 是当前 DataPicker 实例。
            initial_points: 初始数据点，支持以下格式：
                - (x, y) 元组，x 和 y 为 array-like
                - [(x1, y1), (x2, y2), ...] 列表
                初始点不会记录到撤销栈中。

        Examples:
            >>> import matplotlib.pyplot as plt
            >>> import numpy as np
            >>> from qulab.visualization.widgets import DataPicker
            >>>
            >>> fig, ax = plt.subplots()
            >>> x = np.linspace(0, 10, 100)
            >>> ax.plot(x, np.sin(x))
            >>>
            >>> # 示例：自动拟合二次函数并绘制拟合曲线
            >>>
            >>> def on_changed(picker):
            ...     x_data, y_data = picker.get_xy()
            ...
            ...     # 如果点数大于等于4，进行二次函数拟合
            ...     if len(x_data) >= 4:
            ...         # 二次函数拟合: y = ax^2 + bx + c
            ...         coeffs = np.polyfit(x_data, y_data, 2)
            ...         p = np.poly1d(coeffs)
            ...
            ...         # 生成拟合曲线的 x 值
            ...         x_fit = np.linspace(x_data.min(), x_data.max(), 100)
            ...         y_fit = p(x_fit)
            ...
            ...         # 更新或创建拟合曲线
            ...         if picker.namespace.get('fit_line', None) is None:
            ...             fit_line, = ax.plot(x_fit, y_fit, 'g--',
            ...                                 label='Quadratic fit')
            ...             picker.namespace['fit_line'] = fit_line
            ...         else:
            ...             picker.namespace['fit_line'].set_data(x_fit, y_fit)
            ...     else:
            ...         # 点数不足时删除拟合曲线
            ...         if picker.namespace.get('fit_line', None) is not None:
            ...             picker.namespace['fit_line'].remove()
            ...             picker.namespace['fit_line'] = None
            ...
            >>> picker = DataPicker(ax, on_changed=on_changed)
            >>> plt.show()
        """
        self.points_and_text = {}
        self.points = None
        self.hline = None
        self.vline = None
        self.text = None
        if ax is None:
            ax = plt.gca()
        self.ax = ax
        self.mode = 'pick'
        self.coord_display = 'hidden'  # 坐标显示模式: 'white', 'black', 'hidden'

        # 长按检测相关属性
        self.long_press_threshold = long_press_threshold
        self.long_press_timer = None
        self.pending_point = None
        self.is_long_press = False
        self._press_start_time = None

        # 撤销/重做栈
        self.undo_stack = []
        self.redo_stack = []

        # 数据变化回调函数
        self.on_changed = on_changed

        # 拟合相关属性（由 set_fitter 方法配置）
        self._fit_model = None
        self._fit_is_legacy = False
        self._fit_min_points = 3
        self._fit_robust = True
        self._fit_autofit_kwargs: dict = {}
        self._fit_line_style = 'g--'
        self._fit_line_label = None

        # 绑定事件
        self.ax.figure.canvas.mpl_connect('button_press_event', self.on_click)
        self.ax.figure.canvas.mpl_connect('button_release_event',
                                          self.on_release)
        self.ax.figure.canvas.mpl_connect('key_press_event', self.on_key_press)
        self.namespace = {}  # 用于存储用户自定义的变量供 on_changed 回调函数使用

        # 预填充初始数据点
        if initial_points is not None:
            self.add_points(*self._normalize_points(initial_points), record=False)

    def _set_active(self):
        """将当前 picker 设为激活状态（最近操作）。"""
        DataPicker._active_picker = self

    def _trigger_changed(self):
        """触发数据变化回调函数。"""
        if self.on_changed is not None:
            self.on_changed(self)

    def on_key_press(self, event):
        """处理键盘按键事件。

        支持的快捷键：
        - 'z': 撤销上一步操作（仅当本 picker 是最近操作的 picker 时生效）
        - 'r': 重做上一步撤销的操作（仅当本 picker 是最近操作的 picker 时生效）
        - 'a': 切换选取模式（全局生效）
        - 'c': 切换坐标标签显示模式（白色 -> 黑色 -> 隐藏）
        - 'f': 强制重新拟合（仅当本 picker 设置了拟合函数时生效）

        Args:
            event: Matplotlib KeyEvent 对象，包含按键信息
        """
        if event.key == 'z':
            # 只有最近操作的 picker 响应撤销
            if DataPicker._active_picker is self:
                self.undo()
        elif event.key == 'r':
            # 只有最近操作的 picker 响应重做
            if DataPicker._active_picker is self:
                self.redo()
        elif event.key == 'a':
            # 切换模式（全局生效）
            if self.mode != 'pick':
                self.mode = 'pick'
            else:
                self.mode = 'default'
        elif event.key == 'c':
            # 切换坐标显示模式（仅激活的 picker 响应）
            if DataPicker._active_picker is self:
                self.cycle_coord_display()
        elif event.key == 'f':
            # 强制重新拟合（仅激活的 picker 响应）
            if DataPicker._active_picker is self and hasattr(self, '_fit_func'):
                self.refit()

    def cycle_coord_display(self):
        """循环切换坐标标签显示模式。

        模式循环顺序：黑色 -> 隐藏 -> 白色 -> 黑色
        更新所有现有坐标标签的显示状态。
        """
        # 切换到下一个模式
        if self.coord_display == 'black':
            self.coord_display = 'hidden'
        elif self.coord_display == 'hidden':
            self.coord_display = 'white'
        else:  # white
            self.coord_display = 'black'

        # 更新所有坐标标签的显示
        self._update_coord_display()

    def _update_coord_display(self):
        """更新所有坐标标签的显示状态。

        根据当前的 coord_display 模式更新所有文本标签：
        - 'white': 白色文字
        - 'black': 黑色文字
        - 'hidden': 隐藏标签
        """
        for _point, text in self.points_and_text.items():
            if self.coord_display == 'white':
                text.set_visible(True)
                text.set_color('white')
            elif self.coord_display == 'black':
                text.set_visible(True)
                text.set_color('black')
            else:  # hidden
                text.set_visible(False)

        self.ax.figure.canvas.draw()

    def on_click(self, event):
        """处理鼠标点击/触摸板按下事件。

        在 'pick' 模式下：
        - 鼠标左键（button=1）/轻点：添加数据点
        - 点击已存在的点：启动长按检测定时器
        - 鼠标右键（button=3）：删除距离点击位置 10 像素内的数据点

        Args:
            event: Matplotlib MouseEvent 对象，包含点击位置和按钮信息
        """
        if self.mode != 'pick' or event.inaxes is not self.ax:
            return

        # 鼠标右键直接删除点
        if event.button == 3:
            self._try_remove_at(event.xdata, event.ydata, event.x, event.y)
            return

        # 只处理左键
        if event.button != 1:
            return

        # 检查是否点击了已存在的点
        existing_point = self._find_nearby_point(event.xdata, event.ydata)

        if existing_point:
            # 点击了已存在的点，启动长按检测
            self.is_long_press = False
            self._start_long_press_timer(existing_point)
        else:
            # 点击空白处，记录位置用于检测是否是轻点
            self.pending_point = (event.xdata, event.ydata)

    def on_release(self, event):
        """处理鼠标释放/触摸板抬起事件。

        如果是长按则忽略（长按已在定时器中处理删除），
        否则根据位置添加新点。

        Args:
            event: Matplotlib MouseEvent 对象
        """
        if self.mode != 'pick' or event.inaxes is not self.ax:
            self._cancel_long_press_timer()
            return

        if event.button not in (1, 3):
            self._cancel_long_press_timer()
            return

        # 取消长按定时器
        self._cancel_long_press_timer()

        if self.is_long_press:
            # 长按已触发删除，重置状态
            self.is_long_press = False
            self.pending_point = None
            return

        # 检查是否是点击空白处添加新点（左键轻点）
        if event.button == 1 and self.pending_point:
            xdata, ydata = self.pending_point
            existing = self._find_nearby_point(xdata, ydata)
            if not existing:
                self._add_point(xdata, ydata)

        self.pending_point = None

    def _find_nearby_point(self, xdata, ydata, pixel_threshold=20):
        """查找距离给定坐标最近的点。

        Args:
            xdata: 数据坐标 x
            ydata: 数据坐标 y
            pixel_threshold: 像素距离阈值，默认 20 像素

        Returns:
            tuple or None: 找到的点坐标 (x, y) 或 None
        """
        if not self.points_and_text:
            return None

        for point in self.points_and_text:
            px_display, py_display = self.ax.transData.transform(point)
            x_display, y_display = self.ax.transData.transform((xdata, ydata))

            distance = np.sqrt((px_display - x_display)**2 +
                               (py_display - y_display)**2)
            if distance < pixel_threshold:
                return point
        return None

    def _start_long_press_timer(self, point):
        """启动长按检测定时器。

        Args:
            point: 待检测的点坐标
        """
        self.pending_point = point
        self.long_press_timer = threading.Timer(self.long_press_threshold,
                                                self._on_long_press)
        self.long_press_timer.start()

    def _cancel_long_press_timer(self):
        """取消长按检测定时器。"""
        if self.long_press_timer:
            self.long_press_timer.cancel()
            self.long_press_timer = None

    def _on_long_press(self):
        """长按事件处理函数。"""
        self.is_long_press = True
        if self.pending_point and self.pending_point in self.points_and_text:
            self._remove_point(self.pending_point)

    def _try_remove_at(self, _xdata, _ydata, xdisplay, ydisplay):
        """尝试删除指定位置的点（用于右键点击）。

        Args:
            _xdata: 数据坐标 x（未使用）
            _ydata: 数据坐标 y（未使用）
            xdisplay: 屏幕坐标 x（像素）
            ydisplay: 屏幕坐标 y（像素）
        """
        for point, _ in list(self.points_and_text.items()):
            point_xdisplay, point_ydisplay = self.ax.transData.transform_point(
                point)

            distance = np.sqrt((point_xdisplay - xdisplay)**2 +
                               (point_ydisplay - ydisplay)**2)
            if distance < 10:
                self._remove_point(point)
                break

    def _add_point(self, xdata, ydata, record=True):
        """添加新点并记录到撤销栈。

        同时将当前 picker 设为激活状态。

        Args:
            xdata: 点的 x 坐标
            ydata: 点的 y 坐标
            record: 是否记录到撤销栈，默认 True。设为 False 用于预填充初始点。
        """
        point = (xdata, ydata)

        # 检查点是否已存在
        if point in self.points_and_text:
            return

        # 设为激活 picker
        self._set_active()

        # 创建文本标签，根据当前显示模式设置颜色和可见性
        text = self._create_coord_text(point)
        self.points_and_text[point] = text

        # 记录操作到撤销栈
        if record:
            self.undo_stack.append(('add', point))
            self.redo_stack.clear()

        # 更新显示
        x, y = self.get_xy()
        if self.points is None:
            self.points, = self.ax.plot(x, y, 'ro')
        else:
            self.points.set_data(x, y)

        self._trigger_changed()
        self.ax.figure.canvas.draw()

    def _remove_point(self, point):
        """删除指定点并记录到撤销栈。

        同时将当前 picker 设为激活状态。

        Args:
            point: 要删除的点坐标 (x, y)
        """
        if point not in self.points_and_text:
            return

        # 设为激活 picker
        self._set_active()

        # 记录操作到撤销栈
        self.undo_stack.append(('remove', point, self.points_and_text[point]))
        self.redo_stack.clear()

        # 删除点
        text = self.points_and_text.pop(point)
        text.remove()

        # 更新显示
        if self.points_and_text:
            x, y = self.get_xy()
            self.points.set_data(x, y)
        else:
            self.points.remove()
            self.points = None

        self._trigger_changed()
        self.ax.figure.canvas.draw()

    def undo(self):
        """撤销上一步操作。

        只有当前 picker 是最近操作的 picker 时才会执行撤销。
        按 'z' 键触发。
        """
        if DataPicker._active_picker is not self or not self.undo_stack:
            return
        self._apply_history(self.undo_stack.pop(), self.redo_stack)

    def _apply_history(self, action, target_stack):
        """执行一条历史记录并推入对面的栈。

        Args:
            action: 从源栈取出的操作记录
            target_stack: 目标栈（撤销时是 redo_stack，重做时是 undo_stack）
        """
        kind = action[0]
        if kind == 'add':
            point = action[1]
            if point in self.points_and_text:
                text = self.points_and_text.pop(point)
                text.remove()
                target_stack.append(('add', point))
        elif kind == 'remove':
            point, text = action[1], action[2]
            self.points_and_text[point] = text
            self.ax.add_artist(text)
            target_stack.append(('remove', point, text))
        elif kind == 'add_batch':
            for point in action[1]:
                if point in self.points_and_text:
                    self.points_and_text.pop(point).remove()
            target_stack.append(action)
        elif kind == 'remove_batch':
            for point, text in action[1]:
                self.points_and_text[point] = text
                self.ax.add_artist(text)
            target_stack.append(action)
        elif kind == 'clear':
            for point, text in action[1]:
                self.points_and_text[point] = text
                self.ax.add_artist(text)
            target_stack.append(action)
        self._redraw_points()
        self._trigger_changed()

    def _create_coord_text(self, point):
        """根据当前显示模式创建坐标文本标签。

        Args:
            point: 点坐标 (x, y)

        Returns:
            Matplotlib Text 对象
        """
        x, y = point
        label = f'({x:.2f}, {y:.2f})'
        if self.coord_display == 'white':
            return self.ax.text(x, y, label, verticalalignment='center', color='white')
        if self.coord_display == 'black':
            return self.ax.text(x, y, label, verticalalignment='center', color='black')
        # hidden
        return self.ax.text(x, y, label, verticalalignment='center', visible=False)

    def redo(self):
        """重做上一步撤销的操作。

        只有当前 picker 是最近操作的 picker 时才会执行重做。
        按 'r' 键触发。
        """
        if DataPicker._active_picker is not self or not self.redo_stack:
            return
        action = self.redo_stack.pop()
        kind = action[0]
        if kind == 'add':
            point = action[1]
            if point not in self.points_and_text:
                self.points_and_text[point] = self._create_coord_text(point)
                self.undo_stack.append(('add', point))
        elif kind == 'remove':
            point, text = action[1], action[2]
            if point in self.points_and_text:
                self.points_and_text.pop(point)
                text.remove()
                self.undo_stack.append(('remove', point, text))
        elif kind == 'add_batch':
            for point in action[1]:
                if point not in self.points_and_text:
                    self.points_and_text[point] = self._create_coord_text(point)
            self.undo_stack.append(action)
        elif kind == 'remove_batch':
            for point, text in action[1]:
                if point in self.points_and_text:
                    self.points_and_text.pop(point)
                    text.remove()
            self.undo_stack.append(action)
        elif kind == 'clear':
            for point, text in action[1]:
                if point in self.points_and_text:
                    self.points_and_text.pop(point)
                    text.remove()
            self.undo_stack.append(action)
        self._redraw_points()
        self._trigger_changed()

    def get_xy(self):
        """获取已选取的所有数据点坐标。

        Returns:
            tuple: (x, y) 两个 numpy 数组，按 x 坐标升序排列。
                   如果没有选取任何点，返回两个空数组。

        Examples:
            >>> picker = DataPicker(ax)
            >>> # ... 在图表上选取一些点 ...
            >>> x, y = picker.get_xy()
            >>> print(f"选取了 {len(x)} 个点")
            >>> # x 和 y 已按 x 坐标排序
        """
        if self.points_and_text:
            data = np.asarray(list(self.points_and_text.keys()))
            x, y = data[:, 0], data[:, 1]

            index = np.argsort(x)
            x = np.asarray(x)[index]
            y = np.asarray(y)[index]
            return x, y
        return np.array([]), np.array([])

    @staticmethod
    def _normalize_points(points):
        """将不同格式的输入点标准化为 (x, y) 数组。

        Args:
            points: 以下格式之一：
                - (x, y) 元组，x 和 y 为 array-like
                - [(x1, y1), (x2, y2), ...] 列表

        Returns:
            tuple: (x, y) 两个 numpy 数组

        Raises:
            ValueError: 如果输入格式无法识别
        """
        if isinstance(points, tuple) and len(points) == 2:
            # (x_array, y_array) 格式
            return np.asarray(points[0], dtype=float), np.asarray(points[1], dtype=float)
        if isinstance(points, (list, np.ndarray)):
            # [(x1, y1), (x2, y2), ...] 格式
            arr = np.asarray(points, dtype=float)
            if arr.ndim == 2 and arr.shape[1] == 2:
                return arr[:, 0], arr[:, 1]
        raise ValueError(
            f"无法解析 points 格式: {type(points)}。"
            "支持的格式: (x_array, y_array) 或 [(x1, y1), (x2, y2), ...]"
        )

    def add_points(self, x, y, record=True):
        """批量添加数据点。

        Args:
            x: x 坐标数组（array-like）
            y: y 坐标数组（array-like）
            record: 是否记录到撤销栈，默认 True。设为 False 时整个批量操作
                作为不可撤销的初始数据。

        Examples:
            >>> picker = DataPicker(ax)
            >>> picker.add_points([1, 2, 3], [4, 5, 6])
            >>> # 或传入初始点不记录撤销
            >>> picker.add_points([0, 1], [0, 1], record=False)
        """
        x = np.asarray(x, dtype=float).ravel()
        y = np.asarray(y, dtype=float).ravel()
        if len(x) != len(y):
            raise ValueError(f"x 和 y 长度必须相同，当前 x: {len(x)}, y: {len(y)}")
        if record:
            self._set_active()
            self.undo_stack.append(('add_batch', list(zip(x, y))))
            self.redo_stack.clear()
        for xi, yi in zip(x, y):
            if (xi, yi) not in self.points_and_text:
                text = self._create_coord_text((xi, yi))
                self.points_and_text[(xi, yi)] = text
        self._redraw_points()
        self._trigger_changed()

    def remove_points(self, x, y):
        """批量删除指定坐标的数据点。

        仅删除坐标精确匹配的点，不存在的点会被静默忽略。

        Args:
            x: x 坐标数组（array-like）
            y: y 坐标数组（array-like）

        Examples:
            >>> picker = DataPicker(ax, initial_points=([1, 2, 3], [4, 5, 6]))
            >>> picker.remove_points([2], [5])  # 删除 (2, 5) 这个点

        Raises:
            ValueError: 如果 x 和 y 长度不同
        """
        x = np.asarray(x, dtype=float).ravel()
        y = np.asarray(y, dtype=float).ravel()
        if len(x) != len(y):
            raise ValueError(f"x 和 y 长度必须相同，当前 x: {len(x)}, y: {len(y)}")
        removed = []
        for xi, yi in zip(x, y):
            point = (xi, yi)
            if point in self.points_and_text:
                text = self.points_and_text.pop(point)
                text.remove()
                removed.append((point, text))
        if removed:
            self._set_active()
            self.undo_stack.append(('remove_batch', removed))
            self.redo_stack.clear()
            self._redraw_points()
            self._trigger_changed()

    def clear(self):
        """清除所有已选取的数据点。

        操作会记录到撤销栈，可通过 undo() 恢复。

        Examples:
            >>> picker = DataPicker(ax)
            >>> picker.add_points([1, 2], [3, 4])
            >>> picker.clear()
            >>> x, y = picker.get_xy()
            >>> len(x)  # 0
        """
        if not self.points_and_text:
            return
        self._set_active()
        saved = list(self.points_and_text.items())
        self.undo_stack.append(('clear', saved))
        self.redo_stack.clear()
        for _point, text in saved:
            text.remove()
        self.points_and_text.clear()
        self._redraw_points()
        self._trigger_changed()

    def _redraw_points(self):
        """根据当前 points_and_text 刷新图表上的数据点显示。"""
        if self.points_and_text:
            x, y = self.get_xy()
            if self.points is None:
                self.points, = self.ax.plot(x, y, 'ro')
            else:
                self.points.set_data(x, y)
        else:
            if self.points is not None:
                self.points.remove()
                self.points = None
        self.ax.figure.canvas.draw()

    def set_fitter(
        self,
        fit_func: Optional[Callable] = None,
        *,
        model=None,
        min_points: int = 3,
        fit_line_style: str = 'g--',
        fit_line_label: Optional[str] = None,
        robust: bool = True,
        **autofit_kwargs,
    ):
        """配置实时拟合功能。

        当选中的数据点数量达到 min_points 时，会自动进行拟合，
        并在图表上显示拟合曲线。拟合结果存储在 picker.namespace 中。

        支持两种用法：
        - 新用法（推荐）：传入 lmfit.Model 实例，利用 AutoFit 引擎
          picker.set_fitter(model=GaussianModel())
        - 旧用法（兼容）：传入普通函数，内部自动包装
          picker.set_fitter(my_func, min_points=4)

        快捷键：
        - 'f': 强制重新拟合（即使数据点没有变化）

        Args:
            fit_func: 拟合函数，签名为 fit_func(x, *params) -> y（旧 API，兼容）
            model: lmfit.Model 实例（新 API，推荐）
            min_points: 触发拟合的最小数据点数，默认 3
            fit_line_style: 拟合曲线的线型，默认 'g--'（绿色虚线）
            fit_line_label: 拟合曲线的图例标签，默认为 None
            robust: 是否启用鲁棒拟合（仅 model= 时有效），默认 True
            **autofit_kwargs: 传递给 AutoFit 的额外参数

        Examples:
            >>> import matplotlib.pyplot as plt
            >>> import numpy as np
            >>> from qulab.visualization.widgets import DataPicker
            >>> from qulab.fit.models import SineModel
            >>>
            >>> fig, ax = plt.subplots()
            >>> x = np.linspace(0, 10, 100)
            >>> ax.plot(x, np.sin(x) + 0.1 * np.random.randn(100))
            >>>
            >>> picker = DataPicker(ax)
            >>> picker.set_fitter(model=SineModel(), min_points=4)
            >>> plt.show()
            >>>
            >>> # 旧用法仍然支持
            >>> def sin_fit(x, a, f, p, o):
            ...     return a * np.sin(2*np.pi*f*x + p) + o
            >>> picker.set_fitter(sin_fit, min_points=4)
        """
        if model is not None:
            # 新 API：lmfit.Model
            self._fit_model = model
            self._fit_is_legacy = False
        elif fit_func is not None:
            # 旧 API：包装裸函数为 lmfit.Model
            from qulab.fit._bridge import make_model_from_func  # pylint: disable=import-outside-toplevel
            self._fit_model = make_model_from_func(fit_func)
            self._fit_is_legacy = True
        else:
            # 清除拟合配置
            self._fit_model = None
            self.on_changed = None
            return

        self._fit_min_points = min_points
        self._fit_line_style = fit_line_style
        self._fit_line_label = fit_line_label
        self._fit_robust = robust
        self._fit_autofit_kwargs = autofit_kwargs

        # 设置 on_changed 回调
        self.on_changed = self._on_changed_with_fit
        self._do_fit()

    def _do_fit(self) -> bool:
        """执行拟合并更新图表。

        Returns:
            bool: 拟合是否成功
        """
        if not hasattr(self, '_fit_model') or self._fit_model is None:
            return False

        x_data, y_data = self.get_xy()

        if len(x_data) < self._fit_min_points:
            fit_line = self.namespace.get('fit_line')
            if fit_line is not None:
                fit_line.remove()
                self.namespace['fit_line'] = None
                self.namespace['fit_result'] = None
                self.ax.figure.canvas.draw()
            return False

        try:
            from qulab.fit.pipeline import AutoFit  # pylint: disable=import-outside-toplevel

            fitter = AutoFit(
                robust=self._fit_robust,
                **getattr(self, '_fit_autofit_kwargs', {}),
            )
            result = fitter.fit(x_data, y_data, model=self._fit_model)
            self.namespace['fit_result'] = result

            # 绘制拟合曲线
            x_fit = np.linspace(x_data.min(), x_data.max(), 200)
            y_fit = result.predict(x_fit)

            fit_line = self.namespace.get('fit_line')
            if fit_line is None:
                fit_line, = self.ax.plot(
                    x_fit, y_fit, self._fit_line_style,
                    label=self._fit_line_label,
                )
                self.namespace['fit_line'] = fit_line
            else:
                fit_line.set_data(x_fit, y_fit)

            self.ax.figure.canvas.draw()
            return result.success

        except ImportError:
            print("Warning: scipy is required for fitting. "
                  "Install with: pip install scipy")
            return False
        except (RuntimeError, ValueError, OverflowError):
            return False

    def _on_changed_with_fit(self, picker):
        """on_changed 回调函数，包含拟合逻辑。"""
        self._do_fit()

    def refit(self):
        """强制重新拟合当前数据。按 'f' 键触发。"""
        if hasattr(self, '_fit_model') and self._fit_model is not None:
            self._do_fit()
