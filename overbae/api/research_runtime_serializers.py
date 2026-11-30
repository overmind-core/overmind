from rest_framework import serializers


class NativeDispatchSerializer(serializers.Serializer):
    action_id = serializers.UUIDField()
    tool = serializers.CharField(max_length=100)
    arguments = serializers.DictField()


class NativeResultSerializer(serializers.Serializer):
    status = serializers.CharField()
    receipt = serializers.UUIDField()
    accepted = serializers.BooleanField(required=False)
    data = serializers.DictField()


class EventProjectionSerializer(serializers.Serializer):
    sequence = serializers.IntegerField(min_value=0)
    event = serializers.DictField()


class EventReceiptSerializer(serializers.Serializer):
    event_id = serializers.IntegerField()
    sequence = serializers.IntegerField()


class RuntimeMessageSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    text = serializers.CharField()
    position = serializers.IntegerField()


class RuntimeBootstrapSerializer(serializers.Serializer):
    conversation_id = serializers.UUIDField()
    model = serializers.CharField()
    api_key = serializers.CharField()
    base_url = serializers.CharField(allow_null=True)
    prompt = serializers.CharField()
    context = serializers.DictField()
    tools = serializers.ListField(child=serializers.DictField())
    messages = RuntimeMessageSerializer(many=True)
    projected_sequence = serializers.IntegerField()
    required_actions = serializers.ListField(child=serializers.UUIDField())


class RuntimeHeartbeatSerializer(serializers.Serializer):
    token = serializers.CharField()
    state = serializers.CharField()
    agent_state = serializers.CharField()
    messages = RuntimeMessageSerializer(many=True)


class MessageAcknowledgementSerializer(serializers.Serializer):
    message_id = serializers.UUIDField()
    event_id = serializers.UUIDField()
