from krita import Krita, DockWidgetFactory, DockWidgetFactoryBase
from .panel import Boost

Krita.instance().addDockWidgetFactory(
    DockWidgetFactory('KritaBoost', DockWidgetFactoryBase.DockPosition.DockRight, Boost))
