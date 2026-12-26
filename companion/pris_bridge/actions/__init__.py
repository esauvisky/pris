from pris_bridge.actions import demo
from pris_bridge.parts import Action

# Action name -> action. The configuration says who may ask for it and where its secrets come from.
ACTIONS: dict[str, Action] = {
    "demo.order_status": demo.ORDER_STATUS,
}
