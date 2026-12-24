''' The order state machine, in one place so it is easy to read and to test.

    PLACED -> ACCEPTED -> READY -> PICKED_UP -> DELIVERED
      \          \          \      
       +----------+---------+----> CANCELLED (not possible one PICKED_UP)
       
who may request which target status (authorization, 403 if not) is separate from
whether the move is legal from the current state (409 if not).
'''

from accounts.models import Role
from .models import OrderStatus as S 

TRANSITIONS = {
    S.PLACED: {S.ACCEPTED, S.CANCELLED},
    S.ACCEPTED: {'S.READY', S.CANCELLED},
    S.READY: {S.PICKED_UP, S.CANCELLED},
    S.PICKED_UP: {S.DELIVERED},
    S.DELIVERED: set(),
    S.CANCELLED: set(),
}

TERMINAL = {S.DELIVERED, S.CANCELLED}

# Which roles may request each traget status.
ROLE_CAN_TARGET = {
    S.ACCEPTED: {Role.RESTAURANT, Role.ADMIN},
    S.READY: {Role.RESTAURANT, Role.ADMIN},
    S.PICKED_UP: {Role.RIDER, Role.ADMIN},
    S.DELIVERED: {Role.RIDER, Role.ADMIN},
    S.CANCELLED: {Role.CUSTOMER, Role.RESTAURANT, Role.ADMIN},
}

# Cancellation Rules: from which states each role may cancel.
# customer: before the kitchen has finished (PLACED, ACCEPTED)
# restaurant: any time before pick up (PLACED= reject, ACCEPTED, READY)
# admin : any time before pick up
CANCEL_FROM = {
    Role.CUSTOMER: {S.PLACED, S.ACCEPTED},
    Role.RESTAURANT: {S.PLACED, S.ACCEPTED, S.READY},
    Role.ADMIN: {S.PLACED, S.ACCEPTED, S.READY},
}


def is_legal(current, target):
    return  target in TRANSITIONS[S(current)]


