from decimal import Decimal
from rest_framework import serializers
from .models import OrderStatus

def _first(d, *keys):
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return None

def _lating(d):
    # Accept {lat, lng} or {latitude, longitude} (or lon).
    if not isinstance(d, dict):
        return None, None
    return _first(d, "lat", "latitude"), _first(d, "lng", "lon", "longitude")


class ItemSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=120, required=False, default="item")
    quantity = serializers.IntegerField(min_value=1, max_value=50, default=1)
    price = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=Decimal("0"))
    
    def to_internal_value(self, data):
        if isinstance(data, dict): # be liberal in what we accept: qty/unit_price aliases
            data = dict(data)
            if "quantity" not in data and "qty" in data:
                data["quantity"] = data["qty"]
            if "price" not in data and "unit_price" in data:
                data['price'] = data['unit_price']
            if 'name' not in data and 'item_id' in data:
                data['name'] = str(data['item_id'])
                
        return super().to_internal_value(data)
    
    
class CreateOrderSerializer(serializers.Serializer):
    """POST /api/orders body.
    
    {
        'restaurant_id' : '<uuid>',
        'items': [{'name':"Margerita", "quantity": 2, 'price': 239.0}],
        'delivery': {'lat': 22.72. 'lng': 75.86, 'address': 'optional'},
        'total': 498,   # only used when `items` is omitted
    }
    
    """
    
    restaurant_id = serializers.UUIDField()
    items = ItemSerializer(many=True, required=False)
    total = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=Decimal('0.01'), required=False)
    
    def to_internal_value(self, data):
        if not isinstance(data, dict):
            raise serializers.ValidationError({'non_field_errors': ['Expected a JSON object']})
        data = dict(data)
        data.setdefault('restaurant_id', data.get('restaurant'))
        # normalise the many ways clients express the delivery point
        dest = _first(data, "delivery", "delivery_location", "location", "address")
        lat, lng = _lating(dest) if isinstance(dest, dict) else (None, None)
        if lat is None:
            lat, lng = _first(data, 'delivery_lat', 'lat'), _first(data, 'delivery_lng', 'lng', 'lon')
        address = ""
        if isinstance(dest, dict):
            address = dest.get('address') or ""
        elif isinstance(dest, str):
            address = dest
        address = address or data.get('delivery_address') or ""
                
        out =  super().to_internal_value(data)
        errors = {}
        if lat is not None or lng is not None:
            try:
                lat, lng = float(lat), float(lng)
                if not (-90 <= lat <= 90 and -180 <= lng <= 180):
                    raise ValueError
            except (TypeError, ValueError):
                errors['delivery'] = ['lat/lng must be numbers in range']
            out['delivery_lat'], out['delivery_lng'] = lat, lng
            
        out['delivery_address'] = str(address)[:255]
        if errors:
            raise serializers.ValidationError(errors)
        return out
    
    def validate(self, attrs):
        items = attrs.get("items")
        if items:
            attrs['total'] = sum((i['price'] * i['quantity'] for i in items), Decimal('0')).quantize(Decimal("0.01"))
            if attrs['total'] <= 0:
                raise serializers.ValidationError({'items': ['Order total must be greater than 0']})
        elif 'total' not in attrs:
            raise serializers.ValidationError({'items': ['Provide `items` (or a positive `total`)']})
        return attrs
    
    
class StatusChangeSerializer(serializers.Serializer):
    status = serializers.CharField()
    reason = serializers.CharField(max_length=255, required=False, allow_blank=True)
    
    def validate_status(self, value):
        value = value.strip().upper()
        if value not in OrderStatus.values:
            raise serializers.ValidationError(f"Must be one of {", ".join(OrderStatus.values)}")
        return value
    
    
def order_to_dict(order, events=None, tracking=None):
    data = {
        'id': str(order.id),
        'status': order.status,
        'total': float(order.total),
        'payment_status': order.payment_status,
        'customer_id': str(order.customer_id),
        'restaurant_id': str(order.restaurant_id),
        'rider_id': str(order.rider_id) if order.rider_id else None,
        'items': order.items,
        'delivery': {'lat': order.delivery_lat, 'lng': order.delivery_lng, 'address': order.delivery_address},
        'created_at': order.created_at.isoformat(),
        'updated_at': order.updated_at.isoformat(),
    }
    
    if order.status == OrderStatus.CANCELLED:
        data['cancelled_by'] = order.cancelled_by
        data['cancel_reason'] = order.cancel_reanson
    if tracking is not None:
        data['tracking'] = tracking
    if events is not None:
        data['timeline'] = [{'type': e.type, 'at': e.at.isoformat(), **({'meta': e.meta} if e.meta else {})} for e in events]
    return data

        