"""Python object exposed to JavaScript via QWebChannel for the SLD view.

A smaller bridge than MapBridge: the SLD selects elements, places units on
a bar, adds bars, joins two bars with a transformer or a converter, moves
a unit or a branch end to another bar and has the map's right-click menu;
it has no dragging or polyline tracing.
"""

from PySide6.QtCore import QObject, Signal, Slot


class SldBridge(QObject):
    """Bridge between D3.js SLD view and Python GUI model.

    Exposed to JavaScript as ``window.sldBridge`` via QWebChannel.
    JS calls ``@Slot`` methods; Python emits ``Signal``s to propagate changes.
    """

    # Signals emitted toward the Python GUI
    sldReady = Signal()
    elementSelected = Signal(str, str)       # element_type, element_id
    elementHovered = Signal(str, str)        # element_type, element_id
    elementDeselected = Signal()
    svgExported = Signal(str)                # SVG markup string
    placeOnBus = Signal(str, str)            # toolbar mode, bus_id
    equipmentMoved = Signal(str, str, str)   # element_type, element_id, bus_id
    contextAction = Signal(str, str, str)    # action, element_type, element_id
    modeReset = Signal()                     # Escape in a toolbar mode
    addBar = Signal(str)                     # a bus of the substation that gets it
    connectBars = Signal(str, str, str)      # toolbar mode, first bus, second bus
    branchEndMoved = Signal(str, str, str, str)  # type, id, old bus, new bus
    newSubstation = Signal()                 # bar mode, a click outside every substation

    # ------------------------------------------------------------------
    # Slots callable from JavaScript
    # ------------------------------------------------------------------

    @Slot()
    def on_sld_ready(self):
        """Called once the SLD has finished layout and rendering."""
        self.sldReady.emit()

    @Slot(str, str)
    def on_element_selected(self, element_type: str, element_id: str):
        """Called when user clicks an element in the SLD."""
        self.elementSelected.emit(element_type, element_id)

    @Slot(str, str)
    def on_element_hovered(self, element_type: str, element_id: str):
        """Called when user hovers over an element in the SLD."""
        self.elementHovered.emit(element_type, element_id)

    @Slot()
    def on_element_deselected(self):
        """Called when user clicks the SLD background (deselect)."""
        self.elementDeselected.emit()

    @Slot(str)
    def on_svg_exported(self, svg_markup: str):
        """Called by JS with serialized SVG for export."""
        self.svgExported.emit(svg_markup)

    @Slot(str, str)
    def on_place_on_bus(self, mode: str, bus_id: str):
        """A click on a bar in a placing mode (add_generator, ...)."""
        self.placeOnBus.emit(mode, bus_id)

    @Slot(str, str, str)
    def on_equipment_moved(self, element_type: str, element_id: str, bus_id: str):
        """A unit was moved to another bar of its substation."""
        self.equipmentMoved.emit(element_type, element_id, bus_id)

    @Slot(str, str, str)
    def on_context_action(self, action: str, element_type: str, element_id: str):
        """An item of the right-click menu (duplicate, copy, paste, delete)."""
        self.contextAction.emit(action, element_type, element_id)

    @Slot()
    def on_mode_reset(self):
        """Escape pressed in a toolbar mode: back to Select."""
        self.modeReset.emit()

    @Slot(str)
    def on_add_bar(self, bus_id: str):
        """A click in a substation in the bar mode: a new bar beside *bus_id*."""
        self.addBar.emit(bus_id)

    @Slot()
    def on_new_substation(self):
        """A click outside every substation in the bar mode: a new
        substation, whose place is picked on the map."""
        self.newSubstation.emit()

    @Slot(str, str, str)
    def on_connect_bars(self, mode: str, first_bus: str, second_bus: str):
        """Two bars clicked in a transformer, converter or line mode."""
        self.connectBars.emit(mode, first_bus, second_bus)

    @Slot(str, str, str, str)
    def on_branch_end_moved(self, element_type: str, element_id: str,
                            old_bus: str, new_bus: str):
        """'Move end' of a transformer, converter or line, then a click on a bar."""
        self.branchEndMoved.emit(element_type, element_id, old_bus, new_bus)
