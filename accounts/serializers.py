from rest_framework import serializers

from .models import Role, User

class RegisterSerializer(serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField(min_length=8, max_length=128, write_only=True)
    name = serializers.CharField(max_length=120)
    role = serializers.ChoiceField(choices=[Role.CUSTOMER, Role.RESTAURANT, Role.RIDER])
    lat = serializers.FloatField(min_value=-90, max_value=90, required=False)
    lng = serializers.FloatField(min_value=-180, max_value=180, required=False)
    capacity = serializers.IntegerField(min_value=1, max_value=10,required=False, default=2)
    

class LoginSerializer(serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField()
    

def user_to_dict(user: User):
    data = {"id": str(user.id), "email": user.email, "name": user.name, "role": user.role,
                "lat": user.lat, "lng": user.lng}
    if user.role == Role.RIDER and hasattr(user, "rider"):
        data["capacity"] = user.rider.capacity
    return data
