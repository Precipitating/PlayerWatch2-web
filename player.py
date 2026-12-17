class Player:
    """
    Stores player information and most importantly, the events
    """

    def __init__(self, player_name, player_id):
        self.name = player_name
        self.id = player_id
        self.first_half_events = []
        self.second_half_events = []
        self.current_start = None
        self.current_end = None
        self.current_period = None
        self.start_event_type = None
        self.success = None
        self.first_half_output = None
        self.second_half_output =  None
        self.custom_audio = None
        self.action_conclusion = None
        self.filtered_events = None
        self.end_offset = 0
        self.manual_end = None
        self.chosen_transition = None

    def event_is_action_conclusion(self, current_action_conclusion: str) -> bool:
        """
        Simple helper to return if the event's conclusion is succesful or not, and checks if it
        matches the player's setting of only wanting succesful actions (or not)

        Args:
            current_action_conclusion (str): Either Successful or Unsuccessful, should be the current event's conclusion
        """
        return current_action_conclusion == self.action_conclusion